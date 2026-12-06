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


def _scrub_line(line: str) -> str:
    if _UNTRUSTED_START.match(line.strip()) or _UNTRUSTED_END.match(line.strip()):
        return ""
    if not _INJECTION_LINE.search(line):
        return line
    cleaned = _INJECTION_LINE.sub("", line).strip(" \t-|:.")
    if not cleaned or not re.search(r"[A-Za-z0-9]", cleaned):
        return ""
    return cleaned


def _scrub_text(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        cleaned = _scrub_line(line)
        if cleaned:
            kept.append(cleaned)
    return "\n".join(kept).strip()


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


def _wrap_untrusted_page(url: str, plain: str, *, nonce: str | None = None) -> str:
    token = nonce or secrets.token_hex(8)
    return (
        f"Content from {url.strip()}:\n\n"
        f"HEARTH_UNTRUSTED_PAGE_START:{token}\n"
        f"{plain}\n"
        f"HEARTH_UNTRUSTED_PAGE_END:{token}"
    )


def adopt_research_page_for_tool(url: str, body: str) -> str:
    """Sanitize and label fetched page text for tool results (always, not flag-gated)."""
    norm_url = (url or "").strip()
    header, payload = _split_content_from_line(body or "")
    if header:
        match = re.match(r"^content from\s+(.+?):\s*$", header.strip(), re.IGNORECASE)
        if match:
            norm_url = match.group(1).strip()

    had_body = bool(payload.strip())
    inner = _strip_delimiter_block(payload)
    if inner.strip().upper().startswith("TOOL_ERROR"):
        return _scrub_text(inner) or PAGE_FILTERED_TOOL_ERROR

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
            page_url = url_match.group(1) if url_match else ""
            out.append(adopt_research_page_for_tool(page_url, part))
        else:
            out.append("\n".join(_scrub_text(ln) if ln.strip() else ln for ln in part.splitlines()))
    return "\n".join(out)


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
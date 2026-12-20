"""Sanitize and delimit browser page text (HEA-227)."""

from __future__ import annotations

import re
import secrets

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.web_content_sanitize import PAGE_EMPTY_TOOL_ERROR, PAGE_FILTERED_TOOL_ERROR

MAX_BROWSER_VISIBLE_TEXT_CHARS = 12_000
BROWSER_TRUNCATION_MARKER = "… [truncated]"

_UNTRUSTED_START = "HEARTH_UNTRUSTED_PAGE_START"
_UNTRUSTED_END = "HEARTH_UNTRUSTED_PAGE_END"


# HEA-346: cut at the query, fragment, their encoded forms, and ";" path params.
_DISPLAY_URL_CUT = re.compile(r"[?#;]|%3f|%23", re.IGNORECASE)
# A scheme and any slashes (browsers accept "https:host" and "https:////host"), or a
# scheme-relative "//", then the authority up to the path, query or fragment.
_DISPLAY_URL_AUTHORITY = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*:[/\\]*|[/\\]{2,})([^/\\?#]*)")
# Page-text URLs end at whitespace, quotes, commas and markup so neighbours never merge across "@".
_URL_TOKEN = re.compile(r"""(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*:[/\\]{2}[^\s"'<>,]*""")
_BAD_AUTHORITY = re.compile(r"""[\s"'<>,]""")
# HEA-384: scheme-relative "//" in page text, only where a URL can start (not glued to a
# preceding word, path or scheme character) and only when the slashes are followed by a
# non-space character, so "// comment" and "foo//bar" never match. Extra leading slashes
# ("///host") and browser-ignored tabs count as part of the URL. It ends like _URL_TOKEN,
# except that "," and "]" stay in so userinfo and IPv6 hosts are parsed whole; the scrub
# gives back a "," or "]" that is only surrounding punctuation.
_SCHEME_RELATIVE_TOKEN = re.compile(r"""(?<![\w.:/\\%@~+-])/{2,}(?![/\\]|[^\S\t])(?:[^\s"'<>)\]]|\t|\])*""")
# A host a browser would load: dotted name (ASCII, percent-encoded or internationalized),
# "localhost", an IPv4 address in any browser-accepted form (dotted, decimal, hex, octal),
# a bracketed IPv6 literal, or any name with a numeric port. A bare single label ("usr",
# "server") counts only when userinfo marks the token as a URL, so UNC shares and POSIX
# paths keep their text.
_SCHEME_RELATIVE_LABEL_CHARS = r"(?:[^\W/\\?#;:@\[\],]|%[0-9A-Fa-f]{2})"
_SCHEME_RELATIVE_HOST = re.compile(
    rf"(?:(?:{_SCHEME_RELATIVE_LABEL_CHARS}+\.)+{_SCHEME_RELATIVE_LABEL_CHARS}+\.?"
    rf"|localhost|0[xX][0-9A-Fa-f]+|[0-9]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?",
    re.IGNORECASE,
)
_SCHEME_RELATIVE_PORT_HOST = re.compile(rf"{_SCHEME_RELATIVE_LABEL_CHARS}+:[0-9]+")
_SCHEME_RELATIVE_LABEL = re.compile(rf"{_SCHEME_RELATIVE_LABEL_CHARS}+")
# Path end for ";" params: ";" or its encoded form, with or without "name=".
_SCHEME_RELATIVE_PARAM = re.compile(r";|%3b", re.IGNORECASE)


def browser_display_url(url: str | None) -> str:
    """URL safe to show: no userinfo, query, fragment, encoded delimiters, or path params."""
    # Browsers drop tabs/newlines anywhere and trim C0 controls and spaces at the ends.
    text = re.sub(r"[\t\n\r]", "", url or "").strip("".join(map(chr, range(33))))
    prefix = authority = ""
    if match := _DISPLAY_URL_AUTHORITY.match(text):
        prefix, authority = match[1], match[2].rpartition("@")[2]
        if _DISPLAY_URL_CUT.search(authority) or _BAD_AUTHORITY.search(match[2]) or "@" in match[2] and not authority:
            return ""  # Malformed or empty host: show nothing rather than a suffix or another host.
        text = text[match.end():]
    # Cut only after the authority so the shown host is never shorter than the real one.
    return prefix + authority + _DISPLAY_URL_CUT.split(text, maxsplit=1)[0]


def _scrub_scheme_relative_url(match: re.Match[str]) -> str:
    """HEA-384: show a scheme-relative URL like browser_display_url, else leave the text alone."""
    token = match[0]
    slashes = len(token) - len(token.lstrip("/"))
    # Browsers drop tabs and newlines inside URLs, so they cannot hide a delimiter or "@".
    rest = re.sub(r"[\t\n\r]", "", token[slashes:])
    # Give back a trailing "]" or "," (and anything after a "]") that closes surrounding markup.
    trailer = ""
    ipv6 = re.match(r"(?:[^/?#@\[]*@)?\[[^\]]*\]", rest)
    if (bracket := rest.find("]", ipv6.end() if ipv6 else 0)) >= 0:
        rest, trailer = rest[:bracket], rest[bracket:]
    if (comma := rest.find(",")) >= 0 and "@" not in rest[comma:].split("/", 1)[0].split("?", 1)[0]:
        rest, trailer = rest[:comma], rest[comma:] + trailer
    # The authority ends at the path, query or fragment; ";" and "%3F" can be inside userinfo.
    end = re.search(r"[/\\?#]", rest)
    raw_authority = rest[: end.start()] if end else rest
    tail = rest[end.start():] if end else ""
    userinfo, sep, host = raw_authority.rpartition("@")
    if not sep and (cut := re.search(r";|%3f|%23|%3b", raw_authority, re.IGNORECASE)):
        # No userinfo: ";" or an encoded delimiter ends the authority, as in browser_display_url.
        host, tail = raw_authority[: cut.start()], raw_authority[cut.start():] + tail
    if sep and not host:
        return trailer if userinfo else token  # Empty host after credentials: drop, never show a path host.
    host_like = bool(_SCHEME_RELATIVE_HOST.fullmatch(host) or _SCHEME_RELATIVE_PORT_HOST.fullmatch(host))
    # A bare label with userinfo is a URL only with a "user:pass" password, a port, or a path.
    bare_label_url = bool(
        sep and _SCHEME_RELATIVE_LABEL.fullmatch(host) and (":" in userinfo or ":" in host or "/" in tail)
    )
    if not (host_like or bare_label_url):
        return token  # Not a URL host (code, a path, a UNC share): keep the text as written.
    # Cut at a query, fragment, encoded delimiter, or ";" params, like browser_display_url.
    cuts = [m.start() for m in re.finditer(r"[?#]|%3f|%23", tail, re.IGNORECASE)]
    if param := _SCHEME_RELATIVE_PARAM.search(tail):
        cuts.append(param.start())
    if not sep and not cuts:
        return token  # Nothing secret to hide.
    return "/" * slashes + host + (tail[: min(cuts)] if cuts else tail) + trailer


def sanitize_browser_text(text: str) -> str:
    # Keep every line drop the pre-HEA-346 scrub made, so the wider scrub cannot cut into a marker.
    kept = [line for line in (text or "").splitlines()
            if not line.strip() or sanitize_document_text(re.sub(r"""[?#][^\s<>"`]+""", "", line))]
    # HEA-346: show URL-shaped text like browser_display_url. A "?" or "#" followed by a space
    # ends a sentence, so prose after it stays.
    # The query/fragment scrub runs first so it still reaches the end of the whitespace token.
    text = re.sub(r"[?#]\S+", "", "\n".join(kept))
    text = _URL_TOKEN.sub(lambda m: browser_display_url(m[0]), text)
    # HEA-384: scheme-relative URLs carry the same userinfo and encoded-suffix secrets.
    return sanitize_document_text(_SCHEME_RELATIVE_TOKEN.sub(_scrub_scheme_relative_url, text))


def cap_browser_visible_text(text: str, *, limit: int = MAX_BROWSER_VISIBLE_TEXT_CHARS) -> str:
    body = (text or "").strip()
    if len(body) <= limit:
        return body
    return body[: limit - len(BROWSER_TRUNCATION_MARKER)] + BROWSER_TRUNCATION_MARKER


def browser_source_text(text: str) -> str:
    """Return captured page text without the suffix added by the capture limit."""
    if len(text) == MAX_BROWSER_VISIBLE_TEXT_CHARS:
        return text.removesuffix(BROWSER_TRUNCATION_MARKER)
    return text


def wrap_browser_page_for_tool(url: str, raw_text: str) -> str:
    """Untrusted page text for tool results: sanitize, cap, nonce markers."""
    norm_url = browser_display_url(url).strip()
    scrubbed = sanitize_browser_text(raw_text)
    if not scrubbed:
        if not (raw_text or "").strip():
            return PAGE_EMPTY_TOOL_ERROR
        return PAGE_FILTERED_TOOL_ERROR
    capped = cap_browser_visible_text(scrubbed)
    token = secrets.token_hex(8)
    return (
        f"Content from {norm_url}:\n\n"
        f"{_UNTRUSTED_START}:{token}\n"
        f"{capped}\n"
        f"{_UNTRUSTED_END}:{token}"
    )

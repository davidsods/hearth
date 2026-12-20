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
_SCHEME_RELATIVE_TOKEN = re.compile(r"""(?<![\w.:/\\%@~+-])/{2,}(?![/\\\s])(?:[^\s"'<>`)]|\t|\(|\)|\])*""")
# A host a browser would load: dotted name (ASCII, percent-encoded or internationalized),
# "localhost", an IPv4 address in any browser-accepted form (dotted, decimal, hex, octal),
# a bracketed IPv6 literal, or any name with a numeric port. A bare single label ("usr",
# "server") counts only when userinfo marks the token as a URL, so UNC shares and POSIX
# paths keep their text.
_SCHEME_RELATIVE_LABEL_CHARS = r"(?:[^\W/\\?#;:@\[\],()]|-|%[0-9A-Fa-f]{2})"
_SCHEME_RELATIVE_HOST = re.compile(
    rf"(?:(?:{_SCHEME_RELATIVE_LABEL_CHARS}+\.)+{_SCHEME_RELATIVE_LABEL_CHARS}+\.?(?::[0-9]*)?"
    rf"|localhost|0[xX][0-9A-Fa-f]+|[0-9]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]*)?",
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


def _scrub_scheme_relative_url(
    match: re.Match[str], *, link_destination: bool = False, enclosing_bracket: bool = False, enclosing_paren: bool = False
) -> str:
    """HEA-384: show a scheme-relative URL like browser_display_url, else leave the text alone."""
    token = match[0]
    slashes = len(token) - len(token.lstrip("/"))
    # Browsers drop tabs and newlines inside URLs, so they cannot hide a delimiter or "@".
    rest = re.sub(r"[\t\n\r]", "", token[slashes:])
    # The authority ends at the path, query or fragment; ";", "]", ")" and "%3F" can be in userinfo.
    end = re.search(r"[/\\?#]", rest)
    raw_authority = rest[: end.start()] if end else rest
    tail = rest[end.start():] if end else ""
    # Give back a ")" or "]" that closes surrounding markup, unless it sits inside the userinfo.
    trailer = ""
    scan = raw_authority[raw_authority.rfind("@") + 1:] if "@" in raw_authority else raw_authority
    marks = [i for i in (scan.find(")"), scan.find("]")) if i >= 0 and not scan.startswith("[")]
    if scan.startswith("[") and (close := scan.find("]")) >= 0 and close + 1 < len(scan):
        marks.append(close + 1)  # A "]" after the one that closes an IPv6 host is markup.
    if marks:
        cut = len(raw_authority) - len(scan) + min(marks)
        raw_authority, trailer = raw_authority[:cut], raw_authority[cut:] + tail
        tail = ""
    elif (paren := tail.find(")")) >= 0 and enclosing_paren:
        tail, trailer = tail[:paren], tail[paren:]
    elif (bracket := tail.find("]")) >= 0 and (enclosing_bracket or re.match(r"\](?:\s|$)", tail[bracket:])):
        tail, trailer = tail[:bracket], tail[bracket:]
    userinfo, sep, host = raw_authority.rpartition("@")
    if not sep and (cut := re.search(r";|%3f|%23|%3b", raw_authority, re.IGNORECASE)):
        # No userinfo: ";" or an encoded delimiter ends the authority, as in browser_display_url.
        host, tail = raw_authority[: cut.start()], raw_authority[cut.start():] + tail
    if sep and not host:
        # Empty host after credentials: drop, never show a path host. A bare "@" is a path.
        return trailer if userinfo else token
    # Classify a browser-normalized copy (encoded dots decoded, empty port dropped).
    norm_host = re.sub(r"%2e", ".", host, flags=re.IGNORECASE).removesuffix(":")
    host_like = bool(_SCHEME_RELATIVE_HOST.fullmatch(norm_host) or _SCHEME_RELATIVE_PORT_HOST.fullmatch(norm_host))
    # A bare label with userinfo is a URL only with a "user:pass" password, a port, or a path.
    bare_label_url = bool(
        sep and _SCHEME_RELATIVE_LABEL.fullmatch(host) and (":" in userinfo or ":" in host or "/" in tail)
    )
    # A markdown link destination is a URL even with a bare single-label host.
    bare_destination = link_destination and bool(_SCHEME_RELATIVE_LABEL.fullmatch(host))
    if not (host_like or bare_label_url or bare_destination):
        return token  # Not a URL host (code, a path, a UNC share): keep the text as written.
    # Cut at a query, fragment, encoded delimiter, or ";" params, like browser_display_url.
    cuts = [m.start() for m in re.finditer(r"[?#]|%3f|%23", tail, re.IGNORECASE)]
    if param := _SCHEME_RELATIVE_PARAM.search(tail):
        cuts.append(param.start())
    if cuts and trailer and not trailer.startswith((")", "]")):
        trailer = ""  # Text after a comma inside a secret suffix is part of the secret.
    # A comma ends the URL unless it sits in the userinfo.
    if (comma := tail.find(",")) >= 0 and (not cuts or comma < min(cuts)):
        tail, trailer = tail[:comma], tail[comma:] + trailer
        cuts = [c for c in cuts if c < comma]
    if not sep and not cuts and not (bare_destination and _DISPLAY_URL_CUT.search(tail)):
        return token  # Nothing secret to hide.
    shown_host = host.removesuffix(":") if host_like and norm_host != host.removesuffix("%2e") else host
    return "/" * slashes + host + (tail[: min(cuts)] if cuts else tail) + trailer


def _scrub_scheme_relative_text(text: str) -> str:
    # Browsers drop CR and LF inside URLs; join a line break only inside a URL with an "@" host.
    text = re.sub(r"(?<![\w.:/\\\\%@~+-])(/{2,}[^\s]*[^\s/])[\r\n]+(?=[^\s]*@[^\s/]+)", r"\1", text)
    # A tab between the two slashes is dropped by browsers too, when userinfo follows.
    text = re.sub(r"(?<![\w.:/\\%@~+-])/[\t\r\n]+/(?![/\\]|\s)(?=[^\s]*@)", "//", text)
    out = []
    pos = 0
    for m in _SCHEME_RELATIVE_TOKEN.finditer(text):
        if m.start() < pos:
            continue
        before = text[: m.start()]
        link = before.endswith("](")
        out.append(text[pos:m.start()])
        opened = before.rfind("[")
        enclosed = opened >= 0 and "]" not in before[opened:] and "\n" not in before[opened:]
        popen = before.rfind("(")
        eparen = popen >= 0 and ")" not in before[popen:] and "\n" not in before[popen:]
        out.append(_scrub_scheme_relative_url(
            m, link_destination=link, enclosing_bracket=enclosed, enclosing_paren=eparen
        ))
        pos = m.end()
    out.append(text[pos:])
    return "".join(out)


def sanitize_browser_text(text: str) -> str:
    # Keep every line drop the pre-HEA-346 scrub made, so the wider scrub cannot cut into a marker.
    kept = [line for line in (text or "").splitlines()
            if not line.strip() or sanitize_document_text(re.sub(r"""[?#][^\s<>"`]+""", "", line))]
    # HEA-346: show URL-shaped text like browser_display_url. A "?" or "#" followed by a space
    # ends a sentence, so prose after it stays.
    # The query/fragment scrub runs first so it still reaches the end of the whitespace token.
    # HEA-384: scrub scheme-relative URLs before the generic query pass, which stops at tabs.
    joined = _scrub_scheme_relative_text("\n".join(kept))
    kept = joined.split("\n")
    text = re.sub(r"[?#]\S+", "", "\n".join(kept))
    text = _URL_TOKEN.sub(lambda m: browser_display_url(m[0]), text)
    return sanitize_document_text(_scrub_scheme_relative_text(text))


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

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
# non-space, non-slash character, so "// comment", "foo//bar" and "https://" never match.
# The token stays on one line: it ends at whitespace, quotes, "<", ">" or a backtick.
# ",", ")", "]" and "(" stay in so the scrub can apply Markdown and punctuation boundaries.
_SCHEME_RELATIVE_START = re.compile(r"(?<![\w.:/\\%@~+-])/{2,}(?![/\\\s])")
_SCHEME_RELATIVE_STOP = frozenset(" \t\n\r\f\v\"'<>" + chr(96))
# A host a browser would load: dotted name (ASCII, percent-encoded or internationalized),
# "localhost", an IPv4 address in any browser-accepted form (dotted, decimal, hex, octal),
# a bracketed IPv6 literal with an optional port, or any name with a numeric port. A bare
# single label ("usr", "server") counts only when userinfo or a Markdown link destination
# marks the token as a URL, so UNC shares and POSIX paths keep their text.
_SCHEME_RELATIVE_LABEL_CHARS = r"(?:[^\W/\\?#;:@\[\],()]|-|%[0-9A-Fa-f]{2})"
_SCHEME_RELATIVE_HOST = re.compile(
    rf"(?:(?:{_SCHEME_RELATIVE_LABEL_CHARS}+\.)+{_SCHEME_RELATIVE_LABEL_CHARS}+\.?(?::[0-9]*)?"
    rf"|localhost|0[xX][0-9A-Fa-f]+|[0-9]+|\[[0-9A-Fa-f:.]+\](?::[0-9]*)?)",
    re.IGNORECASE,
)
_SCHEME_RELATIVE_PORT_HOST = re.compile(rf"{_SCHEME_RELATIVE_LABEL_CHARS}+:[0-9]+")
_SCHEME_RELATIVE_LABEL = re.compile(rf"{_SCHEME_RELATIVE_LABEL_CHARS}+")
# ";" matrix/session params are ";name=value" (or its encoded "%3B" form), also when userinfo
# puts them straight after the host. A plain ";" as in "report;draft.txt" is not a param.
_SCHEME_RELATIVE_PARAM = re.compile(r"(?:;|%3b)[A-Za-z0-9_.+-]*(?:=|%3d)", re.IGNORECASE)
_SCHEME_RELATIVE_SUFFIX = re.compile(r"[?#]|%3f|%23", re.IGNORECASE)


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


def safe_browser_url(url: str) -> str:
    safe = sanitize_document_text(browser_display_url(url))
    return safe if safe.startswith(("http://", "https://")) else "[page URL unavailable]"


def _scheme_relative_token_end(text: str, start: int, in_parens: bool, in_brackets: bool) -> int:
    """End of the single-line token, respecting balanced Markdown ")" and enclosing "]"."""
    depth = 0
    ipv6_open = False
    i = start
    while i < len(text):
        ch = text[i]
        if ch in _SCHEME_RELATIVE_STOP:
            break
        if ch == "(":
            depth += 1
        elif ch == ")":
            if in_parens and depth == 0:
                break  # The ")" that closes the enclosing "(...)" is a boundary.
            depth = max(depth - 1, 0)
        elif ch == "[":
            ipv6_open = True
        elif ch == "]" and not ipv6_open and in_brackets:
            break
        elif ch == "]":
            ipv6_open = False
        i += 1
    return i


def _scrub_scheme_relative_token(token: str, *, link_destination: bool) -> str:
    """HEA-384: show a scheme-relative URL like browser_display_url, else leave the text alone."""
    slashes = len(token) - len(token.lstrip("/"))
    rest = token[slashes:]
    prefix = "/" * slashes
    # The authority ends at the path, query or fragment; ";" can sit inside userinfo.
    end = re.search(r"[/\\?#]", rest)
    raw_authority = rest[: end.start()] if end else rest
    tail = rest[end.start():] if end else ""
    userinfo, sep, host = raw_authority.rpartition("@")
    trailer = ""
    # A comma ends the URL unless userinfo with "@" continues after it.
    if not sep and (comma := raw_authority.find(",")) >= 0:
        raw_authority, trailer = raw_authority[:comma], raw_authority[comma:]
        userinfo, sep, host = raw_authority.rpartition("@")
    if (comma := tail.find(",")) >= 0:
        tail, trailer = tail[:comma], tail[comma:] + trailer
    if sep:
        # ";" params straight after the host, e.g. "//u:p@host;sid=SECRET".
        if param := _SCHEME_RELATIVE_PARAM.search(host):
            host = host[: param.start()]
    elif cut := re.search(r";|%3f|%23|%3b", host, re.IGNORECASE):
        if cut.group(0) == ";" and not _SCHEME_RELATIVE_PARAM.match(host, cut.start()):
            pass  # Not a param: fall through, the host check below keeps the text.
        else:
            host, tail = host[: cut.start()], host[cut.start():] + tail
    if sep and not host:
        # Empty host after credentials: drop, never show a path host. A bare "@" is a path.
        return trailer if userinfo else token
    norm_host = re.sub(r"%2e", ".", host, flags=re.IGNORECASE).removesuffix(":")
    host_like = bool(_SCHEME_RELATIVE_HOST.fullmatch(norm_host) or _SCHEME_RELATIVE_PORT_HOST.fullmatch(norm_host))
    label = bool(_SCHEME_RELATIVE_LABEL.fullmatch(host))
    # A bare label with userinfo is a URL only with a "user:pass" password, a port, or a path.
    bare_label_url = bool(sep and label and (":" in userinfo or ":" in host or "/" in tail))
    bare_destination = link_destination and label
    if not (host_like or bare_label_url or bare_destination):
        return token  # Not a URL host (code, a path, a UNC share): keep the text as written.
    cuts = [m.start() for m in _SCHEME_RELATIVE_SUFFIX.finditer(tail)]
    if param := _SCHEME_RELATIVE_PARAM.search(tail):
        cuts.append(param.start())
    if cuts and trailer.startswith(","):
        # A comma after the secret suffix belongs to the suffix, e.g. ";sid=alpha,beta".
        trailer = ""
    if not sep and not cuts:
        return token  # Nothing secret to hide.
    return prefix + host + (tail[: min(cuts)] if cuts else tail) + trailer


# HEA-407: exotic leftovers of the scheme-relative scrub. Browsers drop tabs and newlines inside a
# URL, so "/<tab>/host" starts one; and a "user:password@" prefix is a credential wherever the
# rest of the URL breaks (a line split in the host, a comma straight after it, a quote in the
# password), so it is dropped on its own. The userinfo scan is bounded, so it stays linear.
_SCHEME_RELATIVE_SPLIT_START = re.compile(r"(?<![\w.:/\\%@~+-])/[\t\r\n]+/(?=[^/\\\s])")
_SCHEME_RELATIVE_USERINFO = re.compile(
    r"(?<![\w.:/\\%@~+-])(/{2,})([^ \f\v/\\@<>" + chr(96) + r"]{1,200}?)@(?=[^\s/\\@])"
)


def _scrub_scheme_relative_credentials(text: str) -> str:
    """Drop a "user:password@" prefix the main scrub could not place (it keeps the url's own scrub first)."""
    return _SCHEME_RELATIVE_USERINFO.sub(
        lambda m: m.group(1) if ":" in m.group(2) else m.group(0), text
    )


def _scrub_scheme_relative_text(text: str) -> str:
    """One left-to-right pass: O(N) with no rescanning or backtracking."""
    text = _SCHEME_RELATIVE_SPLIT_START.sub("//", text)
    out: list[str] = []
    pos = 0
    line_start = 0
    paren = bracket = -1  # Last unclosed "(" / "[" on this line.
    close_paren = close_bracket = -1
    link_open = angle = -1  # Last "](" and "<" on this line.
    i = 0
    n = len(text)
    while i < n:
        match = _SCHEME_RELATIVE_START.search(text, i)
        limit = match.start() if match else n
        # Track Markdown context over the plain text before the next candidate.
        j = i
        while j < limit:
            ch = text[j]
            if ch == "\n":
                line_start = j + 1
                paren = bracket = close_paren = close_bracket = link_open = angle = -1
            elif ch == "(":
                if j >= 2 and text[j - 1] == "]" and text[j - 2] != "\\":
                    link_open = j
                paren = j
            elif ch == ")":
                close_paren = j
            elif ch == "[":
                bracket = j
            elif ch == "]":
                close_bracket = j
            elif ch == "<":
                angle = j
            j += 1
        if not match:
            break
        start = match.start()
        in_parens = paren >= line_start and paren > close_paren
        in_brackets = bracket >= line_start and bracket > close_bracket
        # Link destination: "](" then spaces, optionally "<" then spaces, then the URL.
        k = start
        while k > line_start and text[k - 1] in " \t":
            k -= 1
        if k > line_start and text[k - 1] == "<" and angle == k - 1:
            k -= 1
            while k > line_start and text[k - 1] in " \t":
                k -= 1
        link = link_open >= line_start and link_open == k - 1
        end = _scheme_relative_token_end(text, match.end(), in_parens, in_brackets)
        out.append(text[pos:start])
        out.append(_scrub_scheme_relative_token(text[start:end], link_destination=link))
        pos = i = max(end, match.end())
    out.append(text[pos:])
    return _scrub_scheme_relative_credentials("".join(out))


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

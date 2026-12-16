"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from ipaddress import IPv4Address, IPv6Address
from urllib.parse import quote, urlsplit, urlunsplit

import idna

from hearth_nb.egress_hosts import host_from_https_url, normalize_egress_host
from hearth_nb.egress_policy import log_tool_redirect

_USER_HOST = re.compile(
    r"(?P<url>https?://[^\s<>\"']+)|(?<![\w.。．｡-])(?P<host>(?:[\w-]+[.。．｡])+[\w-]+)",
    re.IGNORECASE,
)
_APOSTROPHE_TRANSLATION = str.maketrans("‘’ʼ´", "''''")
_ADDRESS_CHARS = r"[^\s<>\"'“”«»‹›`]"
_INTENT_ADDRESS = re.compile(
    rf"\b[a-z][a-z0-9+.-]*://{_ADDRESS_CHARS}+"
    rf"|(?<![\w.。．｡-])(?:[\w-]+[.。．｡])+[\w-]+(?::\d+)?(?:[/?#]{_ADDRESS_CHARS}*)?",
    re.IGNORECASE,
)
_LIST_ITEM = re.compile(r" {0,3}(?:[0-9]{1,9}[.)]|[-*+]) {1,4}(?=\S|$)")
_FENCE_LINE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
_QUOTED_SPAN = re.compile(
    r'"[^"]*"|“[^”]*”|«[^»]*»|‹[^›]*›' r"|(?<!\w)'.*?'(?!\w)",
    re.DOTALL,
)
_QUOTED_LINE = re.compile(r"^ {0,3}>[^\n]*", re.MULTILINE)
_PROHIBITION = re.compile(
    r"\b(?:not|never|no|nobody|without|avoid|ignore|refrain|stop|forbid(?:den)?|dont"
    r"|refuse[sd]?|decline[sd]?|cannot|unable|prohibit(?:s|ed|ion)?|off[ -]limits)\b|n't\b",
    re.IGNORECASE,
)
_ATTRIBUTION = re.compile(
    r"\b(?:says|said|reads|text|banner|message|it|page|\w+\s+(?:was|is))\s*:"
    r"|\b(?:said|says|told|wrote|asked)\b.*\bto\b",
    re.IGNORECASE,
)
_NON_DIRECTIVE_START = re.compile(
    r"(?:should|could|can (?:you|i)|would you|will you|do you think|whether|is it)\b",
    re.IGNORECASE,
)
_CONDITIONAL = re.compile(
    r"\b(?:if|unless|assuming|provided|providing|suppose|supposing|in case|as long as"
    r"|maybe|perhaps|hypothetically|possibly)\b",
    re.IGNORECASE,
)
_SELF_DIRECTED = re.compile(r"\b(?:myself|ourselves|on my own)\b", re.IGNORECASE)
_FOLLOW_VERB = r"(?:follow|open|click(?:\s+on)?|visit|go\s+to)"
# Keep the link as the object head. Relative clauses and prepositional phrases
# can describe another target, and a noun after "link" can make it a modifier.
_LINK_OBJECT = (
    r"(?:that\s+)?"
    r"(?:(?!(?:links?|and|or|but|then|that|which|where|whose|whom?"
    r"|about|above|after|among|as|at|before|behind|below|beside|between|by|for|from"
    r"|in|inside|into|near|of|on|onto|over|through|to|under|via|with|within"
    r"|contain(?:s|ed|ing)?|mention(?:s|ed|ing)?|list(?:s|ed|ing)?|includ(?:e[sd]?|ing)"
    r"|show(?:s|ed|ing|n)?|featur(?:e[sd]?|ing)|display(?:s|ed|ing)?|referenc(?:e[sd]?|ing)"
    r"|has|have|having)\b)[\w'’-]+\s+)*?"
    r"(?:(?:one|any|some|each|either)\s+of\s+the\s+)?links?\b"
    r"(?=\s*(?:$|[.,!?;:)\]}…–—])|\s+(?:on|in|at|from|to|for|labeled|labelled|named|called"
    r"|titled|about|whose|that|which|now|and|then|please)(?![\w'’-]))"
)
_FOLLOW_LINK = re.compile(rf"{_FOLLOW_VERB}\s+{_LINK_OBJECT}", re.IGNORECASE)
_LINK_LOOKUP = re.compile(rf"(?:find|get)\s+{_LINK_OBJECT}", re.IGNORECASE)
_NUMBERED_ITEM = re.compile(r"(?<![^\s([{])([0-9]{1,9})\.(?=\s)")
_SENTENCE = re.compile(r"[^.!?]+[.!?]*")
_SENTENCE_PREFIX = re.compile(r"^(?:[\s\0\x01([{]+|[-*+•]\s+|\d+[.)]\s*)*")
_COORDINATOR = r"(?:and(?:\s+then)?|then)"
_CLAUSE_BREAK = re.compile(
    rf",\s*{_COORDINATOR}\s+|[,;:]|\s+{_COORDINATOR}\s+|\s+\x01\s+"
    r"|(?<![^\s([{])[0-9]{1,9}\)\s+",
    re.IGNORECASE,
)
_DIRECTIVE_PREFIX = re.compile(r"^(?:(?:please|and|then|now)\s+)*", re.IGNORECASE)
_SEQUENCE_START = re.compile(r"(?:after|before|first|next|finally)\b", re.IGNORECASE)
_PERSONAL_PRONOUN = re.compile(r"\b(?:i|we|you|he|she|they|me|us)\b", re.IGNORECASE)
_COMMAND_START = re.compile(
    rf"(?:{_FOLLOW_VERB}|find|get|list|show|run|read|use|summarize|explain)(?=\s|$)",
    re.IGNORECASE,
)
_FOLLOW_PRONOUN = re.compile(rf"{_FOLLOW_VERB}\s+(?:it|them)\b", re.IGNORECASE)
# A list item or an action line with an explicit object starts a new clause.
_EXPLICIT_ACTION_LINE = re.compile(
    rf"\n[ \t]*(?:[-*+•][ \t]+|(?=(?:please\s+)?{_FOLLOW_VERB}\s+"
    r"(?:a|an|the|that|one|any|some|each|either|it|them)\b))",
    re.IGNORECASE,
)

MAX_BROWSER_HOSTS_PER_TURN = 3
MAX_REDIRECT_HOPS = 5

READ_ONLY_NAVIGATION_REFUSAL = (
    "BROWSER_REFUSED: read-only browser slice allows GET navigation only; "
    "submits, downloads, and logins are blocked."
)


def hosts_named_in_user_turn(text: str) -> frozenset[str]:
    found: set[str] = set()
    for match in _USER_HOST.finditer(text or ""):
        if url := match["url"]:
            host = host_from_https_url(navigation_url(url.rstrip(".,);")))
        else:
            host = host_from_https_url(navigation_url(f"https://{match['host']}"))
            suffix = host.rsplit(".", 1)[-1] if host else ""
            if not host or "_" in host or not re.fullmatch(r"[a-z]{2,}|xn--[a-z0-9-]+", suffix):
                continue
        if host:
            found.add(host)
    return frozenset(found)


def _mask_intent_address(match: re.Match[str]) -> str:
    address = match[0].rstrip(".!?,;)]}")
    # Keep punctuation for sentence detection and an opaque target for verbs.
    return "\0" + match[0][len(address):]


def _remove_fenced_code(text: str) -> str:
    lines: list[str] = []
    fence = ""
    list_indent = 0
    for line in text.split("\n"):
        # Both fence markers use indentation relative to the list content.
        content = line.expandtabs(4)
        if content.startswith(" " * list_indent):
            content = content[list_indent:]
        elif fence:
            continue
        elif content.strip():
            list_indent = 0
        while not fence and (item := _LIST_ITEM.match(content)):
            list_indent += item.end()
            content = content[item.end():]
        marker = _FENCE_LINE.fullmatch(content)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            lines.append("")
        else:
            lines.append(line)
    return "\n".join(lines)


def _keep_line_breaks(match: re.Match[str]) -> str:
    return "\n" * match[0].count("\n") or " "


def _directive_clauses(sentence: str) -> Iterable[str]:
    lead = True
    for part in _CLAUSE_BREAK.split(sentence):
        clause = _DIRECTIVE_PREFIX.sub("", _SENTENCE_PREFIX.sub("", part)).rstrip()
        if not clause:
            continue
        yield clause
        # Only a command or a leading sequence phrase can introduce another command.
        if not _COMMAND_START.match(clause) and not (
            lead and _SEQUENCE_START.match(clause) and not _PERSONAL_PRONOUN.search(clause)
        ):
            return
        lead = False


def user_turn_requests_link_follow(text: str) -> bool:
    """Recognize plain affirmative link-follow instructions in the user's own message."""
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n").translate(_APOSTROPHE_TRANSLATION)
    body = _INTENT_ADDRESS.sub(_mask_intent_address, body)
    code_free = _INLINE_CODE.sub(_keep_line_breaks, _remove_fenced_code(body))
    own_text = _QUOTED_SPAN.sub(_keep_line_breaks, _QUOTED_LINE.sub(" ", code_free))
    own_text = _EXPLICIT_ACTION_LINE.sub(" \x01 ", own_text)
    # Keep a numbered item inside its sentence so the sentence-level vetoes apply.
    own_text = _NUMBERED_ITEM.sub(r"\1)", own_text)
    own_text = " ".join(own_text.split())
    # Quoted prohibitions still veto the turn. Unpaired backticks can be apostrophes.
    if _PROHIBITION.search(" ".join(code_free.replace("`", "'").split())):
        return False

    found_link = False
    for match in _SENTENCE.finditer(own_text):
        sentence = _SENTENCE_PREFIX.sub("", match[0])
        if _ATTRIBUTION.search(sentence) or _CONDITIONAL.search(sentence):
            # Reported or conditional instructions can continue in later sentences.
            break
        if "?" in sentence or _NON_DIRECTIVE_START.match(sentence) or _SELF_DIRECTED.search(sentence):
            found_link = False
            continue
        for clause in _directive_clauses(sentence):
            if _FOLLOW_LINK.match(clause):
                return True
            if found_link and _FOLLOW_PRONOUN.match(clause):
                return True
            found_link = bool(_LINK_LOOKUP.match(clause))
    return False


def _idna_host(host: str) -> str:
    if not host.isascii():
        host = idna.encode(host, uts46=True).decode("ascii")
    return host.lower()


def _remove_dot_segments(path: str) -> str:
    segments = path.split("/")[1:]
    kept: list[str] = []
    for index, segment in enumerate(segments):
        dot = segment.lower().replace("%2e", ".")
        if dot not in {".", ".."}:
            kept.append(segment)
            continue
        if dot == ".." and kept:
            kept.pop()
        if index == len(segments) - 1:
            kept.append("")
    return "/" + "/".join(kept)


def navigation_url(url: str) -> str:
    """Compare the request URL without a fragment or an explicit default port."""
    try:
        parts = urlsplit(url.strip())
        host = _idna_host(parts.hostname or "")
        port = parts.port
        if "[" in parts.netloc and not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]*)?", parts.netloc):
            return ""
        # Guard against the fetch client's interpreting a host as a different IP literal.
        last_label = host.rstrip(".").rsplit(".", 1)[-1]
        if ":" in host:
            host = IPv6Address(host).compressed
        elif last_label.isdecimal() or re.fullmatch(r"0x[0-9a-f]*", last_label):
            host = str(IPv4Address(host.rstrip(".")))
    except (ValueError, UnicodeError):
        return ""
    if (
        parts.scheme not in {"http", "https"}
        or parts.username is not None
        or not re.fullmatch(r"[a-z0-9._:-]+", host)
    ):
        return ""
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if parts.scheme == "https" else 80):
        authority = f"{authority}:{port}"
    path = _remove_dot_segments(parts.path.replace("\\", "/") or "/")
    path = quote(path, safe="/%:@!$&'()*+,;=-._~[]|")
    query = quote(parts.query, safe="/%?:@!$&()*+,;=-._~[]|")
    return urlunsplit((parts.scheme, authority, path, query, ""))


class BrowserHostScope:
    def __init__(self, *, user_turn_text: str) -> None:
        self._user_hosts = hosts_named_in_user_turn(user_turn_text)
        self._follow_intent = user_turn_requests_link_follow(user_turn_text)
        self._opened_hosts: set[str] = set()
        self._redirect_hosts: set[str] = set()
        self._link_navigation = False
        self._nav_url = ""
        self._nav_host: str | None = None
        self._document_url = ""
        self._page_url = ""
        self._page_links: frozenset[str] = frozenset()
        self._shown: set[str] = set()
        self._pending_listings: dict[str, frozenset[str]] = {}

    def note_page(self, url: str, hrefs: Iterable[str]) -> None:
        self._page_url = url
        self._page_links = frozenset(hrefs)
        self._shown.clear()
        self._pending_listings.clear()

    def note_link_listing(self, page_url: str, hrefs: Iterable[str], result: str) -> None:
        if page_url == self._page_url:
            self._pending_listings[result] = self._page_links.intersection(hrefs)

    def confirm_link_listings(self, messages: Iterable[Mapping[str, object]]) -> None:
        """Match complete listing results by their nonce-bearing content."""
        if not self._pending_listings:
            return
        for message in messages:
            if message.get("role") == "tool" and message.get("name") in ("browser_read", "browser_find_links"):
                content = message.get("content")
                if isinstance(content, str):
                    self._shown.update(self._pending_listings.get(content, ()))
        self._pending_listings.clear()

    def allowed_hosts(self) -> frozenset[str]:
        if self._document_url and self._nav_host:
            return self._user_hosts | {self._nav_host}
        return self._user_hosts

    def _within_host_cap(self, host: str) -> bool:
        return host in self._opened_hosts or len(self._opened_hosts) < MAX_BROWSER_HOSTS_PER_TURN

    def may_open_url(self, url: str, *, method: str = "GET") -> tuple[bool, str | None]:
        normalized = navigation_url(url)
        host = host_from_https_url(normalized)
        if method.upper() != "GET":
            return False, READ_ONLY_NAVIGATION_REFUSAL
        if not host:
            return False, "TOOL_ERROR: browser requires an http(s) URL with a host"
        if not self._within_host_cap(host):
            return False, "TOOL_ERROR: browser exceeded the per-turn host limit"
        if host in self._user_hosts:
            return True, host
        if normalized.startswith("https:") and (host in self._redirect_hosts or url == self._page_url):
            return True, host
        if not self._follow_intent:
            return False, "TOOL_ERROR: the user did not ask to follow or open a link"
        if url not in self._page_links:
            return False, "TOOL_ERROR: this exact URL is not a link on the page the browser last returned"
        if url not in self._shown:
            return False, "TOOL_ERROR: this link has not been shown on the current page"
        if not normalized.startswith("https:"):
            return False, "TOOL_ERROR: following links to other hosts requires https and GET"
        return True, host

    def note_open(self, url: str, *, tool: str = "browser_open") -> str | None:
        ok, detail = self.may_open_url(url)
        if not ok:
            return detail
        assert detail is not None
        # Preserve P1's authorization for ordinary redirects. A link-follow chain
        # grants its exact requests without granting future opens on those hosts.
        self._link_navigation = detail not in self._user_hosts and detail not in self._redirect_hosts
        if self._link_navigation and (source := host_from_https_url(self._page_url)) and source != detail:
            log_tool_redirect(tool, source, detail)
        self.note_page("", ())
        self._nav_url = navigation_url(url)
        return None

    def allow_top_level_request(self, url: str) -> bool:
        normalized = navigation_url(url)
        host = host_from_https_url(normalized)
        if not host or normalized != self._nav_url or not self._within_host_cap(host):
            return False
        self._nav_url = ""
        self._nav_host = host
        self._opened_hosts.add(host)
        if not self._link_navigation and host not in self._user_hosts:
            self._redirect_hosts.add(host)
        self._document_url = normalized
        return True

    def allow_redirect_hop(self, from_url: str, to_url: str, *, tool: str = "browser_open") -> bool:
        source = navigation_url(from_url)
        target = navigation_url(to_url)
        src = host_from_https_url(source)
        dst = host_from_https_url(target)
        if not src or source != self._document_url or self._nav_url:
            return False
        if not dst or not self._within_host_cap(dst):
            return False
        if target.startswith("http:") and (source.startswith("https:") or dst not in self._user_hosts):
            return False
        if dst != src and dst not in self._user_hosts:
            log_tool_redirect(tool, src, dst)
        self._nav_url = target
        return True

    def is_fragment_navigation(self, before: str, after: str) -> bool:
        return (
            bool(self._nav_url)
            and navigation_url(before) == self._nav_url == navigation_url(after)
            and before.partition("#")[1:] != after.partition("#")[1:]
        )

    @staticmethod
    def note_redirect_chain(urls: list[str]) -> bool:
        """Each goto must produce a single request. Redirects are followed by open_url."""
        return len(urls) == 1 and bool(urls[0])

    def finish_open(self, *, success: bool) -> None:
        self._nav_url = ""
        self._link_navigation = False
        if not success:
            self._document_url = ""
            self.note_page("", ())

    def may_request_host(self, host: str) -> bool:
        try:
            label = normalize_egress_host(_idna_host(host))
        except UnicodeError:
            return False
        return bool(label) and label in self.allowed_hosts()

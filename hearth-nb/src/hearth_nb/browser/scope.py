"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import idna

from hearth_nb.browser.evidence import PageObservation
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
    rf"|(?<![\w.。．｡-])(?:[\w-]+[.。．｡])+[a-z][\w-]*(?::\d+)?(?:[/?#]{_ADDRESS_CHARS}*)?",
    re.IGNORECASE,
)
_LIST_MARKER = r"(?:[0-9]{1,9}[.)]|[-*+•])[ \t]+"
_NON_PLAIN_TEXT = re.compile(rf"`|^(?: {{4}}| *\t|[ \t]*(?:{_LIST_MARKER})*(?:~~~|>))", re.MULTILINE)
_LEADING_LIST_MARKER = re.compile(rf"^ {{0,3}}{_LIST_MARKER}")
_PROHIBITION = re.compile(
    r"\b(?:not|never|no|nobody|without|avoid|ignore|refrain|stop|forbid(?:den)?|dont"
    r"|refuse[sd]?|decline[sd]?|cannot|unable|prohibit(?:s|ed|ion)?|off(?:\s+|-)limits)\b|n't\b"
)
_UNIT_BREAK = re.compile(r"[.!;…]+")

_INTENT_PREFIX = re.compile(
    r"(?:(?:please|now|then|ok|okay|first|next|finally|go ahead and"
    r"|use (?:your|the) browser(?: to)?"
    r"|(?:after|before) (?:reading|summarizing) the (?:article|page))(?:[,:] *| ))*"
)
_ACTION_JOIN = re.compile(r" *, *(?:and )?(?:then )?| and (?:then )?| then ")
_FOLLOW_VERB = r"(?:follow|open|click(?: on)?|tap(?: on)?|visit|go to|navigate to)"
_LINK_DETERMINER = r"(?:the|a|an|that|this|these|those|(?:one|any|each|some|either|all|both) of the|all the|both)"
_LINK_ORDINAL = r"(?:first|second|third|fourth|fifth|last|next|top|bottom|other|main|external|1st|2nd|3rd|[45]th)"
_QUOTED_LABEL = r"""(?:"[^"]{1,80}"|'[^']{1,80}'|“[^”]{1,80}”)"""
# A fixed set of link descriptors keeps a different noun phrase from becoming a lookup.
_LINK_DESCRIPTOR = rf"(?:docs|documentation|pricing|partner|open source|step (?:one|two|three)|{_QUOTED_LABEL})"
_LINK_QUALIFIERS = rf"(?:{_LINK_DETERMINER} (?:{_LINK_ORDINAL} )?|{_LINK_ORDINAL} )(?:{_LINK_DESCRIPTOR} )?"
_PAGE_LOCATION = (
    r"(?:\0|(?:the|this|that) (?:page|site|article|post|email)"
    r"|(?:the|your) browser"
    r"|the (?:top|bottom|end|sidebar|footer|header|menu|navigation)(?: of (?:the|this) page)?)"
)
# Unquoted labels and topics are short noun phrases. Keep conjunctions,
# subordinate clauses and postmodifier boundaries out of their word slots.
_TOPIC_WORD = (
    r"(?!(?:and|or|but|then|which|who|whom|that|whose|where|when|while|if|unless|once|until"
    r"|i|we|me|my|our|us|you|your|he|she|they|it|them|their|his|her|will|would|should|could|might"
    r"|can|may|must|myself|ourselves|yourself|later|tomorrow|after|before|because|so|as"
    r"|is|was|are|were|be|been|do|does|did|said|says|told|tell|asked|wrote"
    r"|the|a|an|this|these|those|about|at|for|from|in|on|to|with"
    r"|labeled|labelled|named|called|titled)\b)[a-z0-9][a-z0-9'-]*"
)
_TOPIC = rf"{_TOPIC_WORD}(?: {_TOPIC_WORD}){{0,3}}"
_LABEL = rf"(?:{_QUOTED_LABEL}|{_TOPIC})"
_LINK_POSTMODIFIERS = (
    rf"(?: (?:(?:on|in|at|from) {_PAGE_LOCATION}"
    rf"|(?:to|for|about) (?:(?:the|a|an) )?(?:{_TOPIC}|\0)"
    rf"|(?:labeled|labelled|named|called|titled|whose label is) {_LABEL})){{0,2}}"
)
_IN_BROWSER = r"(?: in (?:the|your) browser)?"
_INTENT_ACTION = re.compile(
    rf"(?:(?P<follow>(?:{_FOLLOW_VERB}|(?:find|get|locate) and {_FOLLOW_VERB}) "
    rf"{_LINK_QUALIFIERS}links?{_LINK_POSTMODIFIERS})"
    rf"|{_FOLLOW_VERB} (?P<pronoun>it|them)"
    rf"|(?:open|visit|go to|navigate to|load) \0{_IN_BROWSER}"
    rf"|(?:find|get) {_LINK_QUALIFIERS}(?P<lookup>links?){_LINK_POSTMODIFIERS}"
    rf"|(?:find|locate) the (?:{_TOPIC_WORD} ){{0,3}}section"
    r"|(?:(?:run|use|call) )?browser_[a-z_]+"
    r"|use only the read-only browser tools \(browser_open, browser_find_links, browser_read\)"
    r"|(?:read|summarize) (?:the (?:page|article)|it|them)"
    r"|thanks|thank you|hi|hello"
    r"|(?:tell me|let me know|report back with|reply with) (?:what (?:you see|you find|you found|it says|the page says)"
    r"|the (?:(?:product|verification|page|link|final) )?(?:title|summary|result|results|answer|heading|price|token|url)"
    r"(?: (?:of|from|on) (?:the (?:page|article|link)|\0))?(?: only)?)"
    r"|report back"
    rf")(?=$|{_ACTION_JOIN.pattern})"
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
    address = match[0].rstrip(".!?,;:)]}…")
    # Keep punctuation for sentence detection and an opaque target for verbs.
    return "\0" + match[0][len(address):]


def user_turn_requests_link_follow(text: str) -> bool:
    """Grant link-follow intent only when the whole turn parses as allowed actions."""
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n").translate(_APOSTROPHE_TRANSLATION)
    if "\0" in body or _NON_PLAIN_TEXT.search(body):
        return False

    masked = _INTENT_ADDRESS.sub(_mask_intent_address, body.lower())
    if "?" in masked or _PROHIBITION.search(masked):
        return False

    found_follow = False
    previous_lookup = None
    for line in masked.split("\n"):
        line = _LEADING_LIST_MARKER.sub("", line, count=1)
        for part in _UNIT_BREAK.split(line):
            unit = " ".join(part.split())
            position = 0
            while position < len(unit):
                start = _INTENT_PREFIX.match(unit, position).end()
                if re.search(r"\b(?:reading|summarizing)\b", unit[position:start]):
                    previous_lookup = None
                action = _INTENT_ACTION.match(unit, start)
                if action is None:
                    return False
                if pronoun := action["pronoun"]:
                    if previous_lookup != ("link" if pronoun == "it" else "links"):
                        return False
                    found_follow = True
                elif action["follow"]:
                    found_follow = True
                previous_lookup = action["lookup"]
                position = action.end()
                if position < len(unit):
                    position = _ACTION_JOIN.match(unit, position).end()
                    if position == len(unit):
                        return False
    return found_follow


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
    def __init__(
        self, *, user_turn_text: str, page_observations: list[PageObservation] | None = None
    ) -> None:
        self.page_observations = [] if page_observations is None else page_observations
        self.tool_result_bucket: Path | None = None
        # HEA-332: True once the runner ran without a workspace, so nanobot cannot offload
        # oversized results and shows the model the plain body[:4000] truncation instead.
        self.tool_results_truncated_inline = False
        # HEA-332: the runner's max_tool_result_chars, recorded alongside the bucket.
        self.tool_result_char_limit: int | None = None
        # HEA-332: acquisition observations, parallel to the tool observations appended by
        # the calling tool. Prefetch reads the filtering signal acquisition recorded.
        self.page_acquisitions: list[PageObservation] = []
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
        # None until provider input has been checked. Keep the results across page opens.
        self.shown_listing_results: set[tuple[str, str]] | None = None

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
        if self.shown_listing_results is None:
            self.shown_listing_results = set()
        for message in messages:
            name = message.get("name")
            if message.get("role") == "tool" and name in ("browser_read", "browser_find_links"):
                content = message.get("content")
                if isinstance(name, str) and isinstance(content, str):
                    self.shown_listing_results.add((name, content))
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

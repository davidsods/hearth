"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlparse

from hearth_nb.egress_hosts import host_from_https_url, normalize_egress_host
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.research_url_policy import urls_from_user_text

_BARE_HOST = re.compile(
    r"\b((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,})\b",
    re.IGNORECASE,
)

# HEA-285 (HEA-227.2): a page link to a new host is followable only when the user
# turn itself asks to follow/open/click/visit a link. Page text never grants intent.
_LINK_FOLLOW_INTENT = (
    re.compile(
        r"\b(?:follow|click|tap|open|visit|go\s+to|navigate\s+to)\b[^.?!\n]{0,40}?\blinks?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\blinks?\b[^.?!\n]{0,40}?\b(?:follow|click|tap|open|visit)\b",
        re.IGNORECASE,
    ),
)
_NEGATED_LINK_FOLLOW = re.compile(
    r"\b(?:don'?t|do\s+not|never|without)\s+(?:\w+\s+){0,2}?"
    r"(?:follow|click|tap|open|visit|go\s+to|navigate\s+to)",
    re.IGNORECASE,
)

# Distinct hosts opened per turn, *including* the starting host: user-named start
# plus at most two link-follow hops to new hosts. The cap gates link-follow grants
# only; hosts the user named are still allowed (they count toward the cap).
MAX_BROWSER_HOSTS_PER_TURN = 3

READ_ONLY_NAVIGATION_REFUSAL = (
    "BROWSER_REFUSED: read-only browser slice allows GET navigation only; "
    "submits, downloads, and logins are blocked."
)


def hosts_named_in_user_turn(text: str) -> frozenset[str]:
    found: set[str] = set()
    for url in urls_from_user_text(text):
        host = host_from_https_url(url)
        if host:
            found.add(host)
    for match in _BARE_HOST.finditer(text or ""):
        found.add(normalize_egress_host(match.group(1)))
    return frozenset(found)


def user_turn_requests_link_follow(text: str) -> bool:
    """True when the user's own message asks to follow/open/click/visit a link."""
    body = text or ""
    if _NEGATED_LINK_FOLLOW.search(body):
        return False
    return any(pattern.search(body) for pattern in _LINK_FOLLOW_INTENT)


class BrowserHostScope:
    """Single place for the per-turn browser host rule (HEA-227 / HEA-285).

    A host is openable when the user named it, a redirect from an allowed host
    reached it, or it was granted by following a link. A link to a *new* host is
    followable only when all hold: (i) the exact absolute href was a link on the
    page the browser tool last returned, (ii) the user turn asked to follow or open
    a link, (iii) https + GET, (iv) the turn stays within
    ``MAX_BROWSER_HOSTS_PER_TURN`` distinct opened hosts. Each hop is logged
    host-only via ``log_tool_redirect``.
    """

    def __init__(self, *, user_turn_text: str) -> None:
        self._user_hosts = hosts_named_in_user_turn(user_turn_text)
        self._link_hosts: set[str] = set()
        self._current_host: str | None = None
        self._follow_intent = user_turn_requests_link_follow(user_turn_text)
        self._page_links: frozenset[str] = frozenset()
        self._opened_hosts: set[str] = set()

    def allowed_hosts(self) -> frozenset[str]:
        return frozenset(self._user_hosts | self._link_hosts)

    def note_page_links(self, hrefs: Iterable[str]) -> None:
        """Replace followable links with those of the page the browser last returned."""
        self._page_links = frozenset(h.strip() for h in hrefs if h and h.strip())

    def _link_follow_refusal(self, url: str, host: str, method: str) -> str | None:
        prefix = f"TOOL_ERROR: host {host!r} was not named in the user's message"
        if not self._follow_intent:
            return (
                f"{prefix}, and the user did not ask to follow or open a link, "
                "so links found on pages cannot be followed to other hosts."
            )
        if url.strip() not in self._page_links:
            return (
                f"{prefix}, and this exact URL is not a link on the page the browser "
                "last returned. Only links on that page can be followed to another host."
            )
        if urlparse(url.strip()).scheme.lower() != "https" or method.upper() != "GET":
            return f"{prefix}; following a link to another host requires https and GET."
        if host not in self._opened_hosts and len(self._opened_hosts) >= MAX_BROWSER_HOSTS_PER_TURN:
            return (
                f"{prefix}; this turn already opened {MAX_BROWSER_HOSTS_PER_TURN} hosts, "
                "the most a turn may reach by following links."
            )
        return None

    def may_open_url(self, url: str, *, method: str = "GET") -> tuple[bool, str | None]:
        host = host_from_https_url(url)
        if not host:
            return False, "TOOL_ERROR: browser requires an http(s) URL with a host"
        if method.upper() != "GET":
            return False, READ_ONLY_NAVIGATION_REFUSAL
        if host in self.allowed_hosts():
            return True, host
        refusal = self._link_follow_refusal(url, host, method)
        if refusal:
            return False, refusal
        return True, host

    def note_open(self, url: str, *, tool: str = "browser_open") -> str | None:
        ok, detail = self.may_open_url(url)
        if not ok:
            return detail
        assert detail is not None
        if detail not in self.allowed_hosts():
            # Link-follow hop to a new host: grant it and log host-only (no path/query).
            src = self._current_host or ""
            self._link_hosts.add(detail)
            if src:
                log_tool_redirect(tool, src, detail)
        self._current_host = detail
        self._opened_hosts.add(detail)
        return None

    def grant_link_navigation(self, tool: str, from_host: str, to_host: str) -> None:
        src = normalize_egress_host(from_host)
        dst = normalize_egress_host(to_host)
        if not dst or dst in self.allowed_hosts():
            return
        if src not in self.allowed_hosts():
            return
        self._link_hosts.add(dst)
        if self._current_host == src:
            self._current_host = dst
        log_tool_redirect(tool, src, dst)

    def may_request_host(self, host: str) -> bool:
        label = normalize_egress_host(host)
        return bool(label) and label in self.allowed_hosts()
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
# turn itself gives an explicit directive to follow/open/click/visit a link. Asking to
# list/find/show links is not enough, and quoted or fenced text in the turn never
# counts. Page text never grants intent.
_LINK_BRIDGE_WORD = r"(?!(?:and|or|then|but|page|site|list|find|show)\b)[\w'-]+"
_LINK_FOLLOW_INTENT = (
    # "follow the link", "open that link", "click the pricing link", "visit the link to ..."
    re.compile(
        r"\b(?:follow|click(?:\s+on)?|tap(?:\s+on)?|open|visit|(?:go|navigate)\s+to)\s+"
        rf"(?:{_LINK_BRIDGE_WORD}\s+){{0,3}}links?\b",
        re.IGNORECASE,
    ),
    # "find the link on the page and open it"
    re.compile(
        r"\blinks?\b[^.?!\n,;]{0,40}?\band\s+(?:then\s+)?"
        r"(?:follow|click|tap|open|visit)\s+(?:it|them)\b",
        re.IGNORECASE,
    ),
)
_NEGATED_LINK_FOLLOW = re.compile(
    r"\b(?:don'?t|do\s+not|never|without)\s+(?:\w+\s+){0,2}?"
    r"(?:follow|click|tap|open|visit|go\s+to|navigate\s+to)",
    re.IGNORECASE,
)
_QUOTED_OR_FENCED = re.compile(
    r"```.*?(?:```|\Z)|`[^`\n]*`|\"[^\"\n]*\"|\u201c[^\u201d\n]*\u201d|^[ \t]*>[^\n]*",
    re.DOTALL | re.MULTILINE,
)

# Distinct top-level hosts a turn may navigate to, *including* the starting host:
# every user-named host opened, link-followed host, and redirect destination counts.
# A new host beyond the cap is refused, whether user-named, followed, or redirected.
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
    """True when the user's own message explicitly asks to follow/open/click/visit a link."""
    body = _QUOTED_OR_FENCED.sub(" ", text or "")
    if _NEGATED_LINK_FOLLOW.search(body):
        return False
    return any(pattern.search(body) for pattern in _LINK_FOLLOW_INTENT)


class BrowserHostScope:
    """Single place for the per-turn browser host rule (HEA-227 / HEA-285).

    ``browser_open`` may navigate to a URL when (a) its host was named in the user
    turn, (b) it is the exact URL of the page the browser last returned (re-read), or
    (c) it follows a link: (i) the exact absolute href was a link on the page the
    browser tool last returned, (ii) the user turn explicitly asked to follow or open
    a link, (iii) https + GET. A link-follow authorizes only that one navigation; it
    is not a standing grant for its host. In every case (iv) the turn stays within
    ``MAX_BROWSER_HOSTS_PER_TURN`` distinct top-level hosts. Each hop to a host that
    is neither user-named nor the current page's host is logged host-only via
    ``log_tool_redirect``.

    Subresources (``may_request_host``) load from user-named hosts, in-scope redirect
    destinations, and the host of the top-level page being shown or navigated to.
    """

    def __init__(self, *, user_turn_text: str) -> None:
        self._user_hosts = hosts_named_in_user_turn(user_turn_text)
        self._redirect_hosts: set[str] = set()
        self._follow_intent = user_turn_requests_link_follow(user_turn_text)
        # Last page the browser successfully returned (only advanced on success).
        self._page_url: str | None = None
        self._page_host: str | None = None
        self._page_links: frozenset[str] = frozenset()
        # Top-level host of the navigation in flight (authorized by ``note_open``).
        self._nav_host: str | None = None
        self._opened_hosts: set[str] = set()
        self._capped_hosts: set[str] = set()

    def allowed_hosts(self) -> frozenset[str]:
        """Hosts the browser may request right now (declared egress for browser tools)."""
        hosts = set(self._user_hosts | self._redirect_hosts)
        for extra in (self._nav_host, self._page_host):
            if extra:
                hosts.add(extra)
        return frozenset(hosts - self._capped_hosts)

    def note_page(self, url: str, hrefs: Iterable[str]) -> None:
        """Record the page the browser just returned: its URL, host, and links."""
        self._page_url = (url or "").strip() or None
        self._page_host = host_from_https_url(url) or None
        self._nav_host = self._page_host
        self._page_links = frozenset(h.strip() for h in hrefs if h and h.strip())

    def note_open_failed(self) -> None:
        """A navigation did not return a page: fail closed on followable links."""
        self._page_links = frozenset()
        self._nav_host = None

    def _cap_refusal(self, host: str) -> str | None:
        if host in self._opened_hosts or len(self._opened_hosts) < MAX_BROWSER_HOSTS_PER_TURN:
            return None
        return (
            f"TOOL_ERROR: this turn already opened {MAX_BROWSER_HOSTS_PER_TURN} hosts, "
            f"the most a turn may reach; {host!r} is refused."
        )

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
        return None

    def may_open_url(self, url: str, *, method: str = "GET") -> tuple[bool, str | None]:
        host = host_from_https_url(url)
        if not host:
            return False, "TOOL_ERROR: browser requires an http(s) URL with a host"
        if method.upper() != "GET":
            return False, READ_ONLY_NAVIGATION_REFUSAL
        cap = self._cap_refusal(host)
        if cap:
            return False, cap
        if host in self._user_hosts:
            return True, host
        if self._page_url and url.strip() == self._page_url:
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
        if detail not in self._user_hosts and detail != self._page_host:
            # Link-follow hop to another host: log host-only (no path/query).
            src = self._page_host or ""
            if src:
                log_tool_redirect(tool, src, detail)
        self._nav_host = detail
        self._opened_hosts.add(detail)
        return None

    def grant_link_navigation(self, tool: str, from_host: str, to_host: str) -> None:
        src = normalize_egress_host(from_host)
        dst = normalize_egress_host(to_host)
        if not dst or dst in self._opened_hosts:
            return
        if src not in self.allowed_hosts():
            return
        if self._cap_refusal(dst):
            # Redirect destination beyond the per-turn host cap: refused for the turn,
            # even if the user named it.
            self._capped_hosts.add(dst)
            return
        already_allowed = dst in self.allowed_hosts()
        self._redirect_hosts.add(dst)
        self._opened_hosts.add(dst)
        if self._nav_host == src:
            self._nav_host = dst
        if not already_allowed:
            log_tool_redirect(tool, src, dst)

    def may_request_host(self, host: str) -> bool:
        label = normalize_egress_host(host)
        return bool(label) and label in self.allowed_hosts()

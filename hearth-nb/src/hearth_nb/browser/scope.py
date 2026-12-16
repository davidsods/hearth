"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlparse, urlsplit, urlunsplit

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
    r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)|`[^`\n]*`|\"[^\"\n]*\"|\u201c[^\u201d\n]*\u201d"
    # Single-quoted spans; an apostrophe inside a word (don't, page's) is not a quote.
    r"|(?<!\w)'[^'\n]*'(?!\w)|\u2018[^\u2019\n]*\u2019|^[ \t]*>[^\n]*",
    re.DOTALL | re.MULTILINE,
)
# Reported speech ("the page says to follow the link", "it told me to click the link")
# relays someone else's instruction; it is not the user's own directive.
_REPORTED_SPEECH = re.compile(
    r"\b(?:says?|said|saying|asks?|asked|tells?|told|wants?\s+(?:me|you|us)|instructs?|"
    r"instructed|claims?|claimed|urges?|urged|directs?|directed)\b"
    r"(?:\s+[\w'-]+){0,3}?\s*,?\s+(?:to|should|must)\b",
    re.IGNORECASE,
)
_CLAUSE_BREAK = re.compile(r"[.?!;:\n]")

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
    for pattern in _LINK_FOLLOW_INTENT:
        for match in pattern.finditer(body):
            before = body[: match.start()]
            breaks = list(_CLAUSE_BREAK.finditer(before))
            clause = before[breaks[-1].end() :] if breaks else before
            if not _REPORTED_SPEECH.search(clause):
                return True
    return False


def _canonical_nav_url(url: str) -> str:
    """Compare top-level URLs the way they go on the wire (no fragment, '/' for empty path)."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return ""
    netloc = (parts.hostname or "").lower()
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", parts.query, ""))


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

    The route handler asks this scope about every top-level (main-frame) request
    (``allow_top_level_request``) and redirect hop (``allow_redirect_hop``): a request
    to a host that is not user-named must be the exact authorized navigation URL; every
    new host counts toward the cap; a hop to a host that is not user-named, and any hop
    of a link-follow navigation, must be https.

    Subresources (``may_request_host``) load only from user-named hosts and the host of
    the active top-level document (the navigation in flight, else the page shown). A new
    navigation drops the previous document's host.
    """

    def __init__(self, *, user_turn_text: str) -> None:
        self._user_hosts = hosts_named_in_user_turn(user_turn_text)
        self._follow_intent = user_turn_requests_link_follow(user_turn_text)
        # Last page the browser successfully returned (only advanced on success).
        self._page_url: str | None = None
        self._page_host: str | None = None
        self._page_links: frozenset[str] = frozenset()
        # Exact top-level URL authorized by ``note_open`` (kept after the page returns
        # so a reload of that same URL still matches).
        self._nav_url: str | None = None
        # Host of the active top-level document: the current hop of the navigation in
        # flight, else the page shown. The only non-user-named host subresources may use.
        self._nav_host: str | None = None
        self._nav_link_hop = False
        self._in_flight = False
        self._opened_hosts: set[str] = set()

    def allowed_hosts(self) -> frozenset[str]:
        """Hosts the browser may request right now (declared egress for browser tools)."""
        hosts = set(self._user_hosts)
        if self._nav_host:
            hosts.add(self._nav_host)
        return frozenset(hosts)

    def note_page(self, url: str, hrefs: Iterable[str]) -> None:
        """Record the page the browser just returned: its URL, host, and links."""
        self._page_url = (url or "").strip() or None
        self._page_host = host_from_https_url(url) or None
        self._nav_host = self._page_host
        self._nav_url = self._page_url
        self._in_flight = False
        self._page_links = frozenset(h.strip() for h in hrefs if h and h.strip())

    def note_open_failed(self) -> None:
        """A navigation did not return a page: fail closed on followable links.

        If a navigation had started, the browser's document is unknown, so the in-flight
        host loses subresource access too.
        """
        self._page_links = frozenset()
        if self._in_flight:
            self._nav_host = None
            self._nav_url = None
            self._nav_link_hop = False
        self._in_flight = False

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
        # A new navigation starts: only its host (plus user-named hosts) stays
        # requestable; the previous document's host is dropped.
        self._nav_url = url.strip()
        self._nav_host = detail
        self._nav_link_hop = detail not in self._user_hosts
        self._in_flight = True
        self._opened_hosts.add(detail)
        return None

    def allow_top_level_request(self, url: str) -> bool:
        """Check a main-frame navigation request before it is sent (route handler).

        A user-named host may be navigated to (within the cap). Any other host only via
        the exact URL ``note_open`` authorized; page-initiated navigations elsewhere are
        refused.
        """
        host = host_from_https_url(url)
        if not host or self._cap_refusal(host):
            return False
        if host in self._user_hosts:
            if self._nav_url is None or _canonical_nav_url(url) != _canonical_nav_url(self._nav_url):
                self._nav_url = url.strip()
                self._nav_link_hop = False
        elif not self._nav_url or _canonical_nav_url(url) != _canonical_nav_url(self._nav_url):
            return False
        elif self._nav_link_hop and urlparse(url.strip()).scheme.lower() != "https":
            return False
        self._nav_host = host
        self._opened_hosts.add(host)
        return True

    def allow_redirect_hop(self, tool: str, from_url: str, to_url: str) -> bool:
        """Check one redirect hop of the top-level navigation (scheme-aware).

        Refused when the destination is a new host beyond the cap, when it is not
        user-named and not https, or when a link-follow navigation downgrades to http.
        """
        to_host = host_from_https_url(to_url)
        if not to_host:
            return False
        scheme = urlparse((to_url or "").strip()).scheme.lower()
        if scheme != "https" and (self._nav_link_hop or to_host not in self._user_hosts):
            return False
        from_host = host_from_https_url(from_url)
        if not from_host:
            return False
        return self._grant_hop(tool, from_host, to_host)

    def _grant_hop(self, tool: str, from_host: str, to_host: str) -> bool:
        src = normalize_egress_host(from_host)
        dst = normalize_egress_host(to_host)
        if not src or not dst:
            return False
        if src != self._nav_host and src not in self._user_hosts:
            return False
        if self._cap_refusal(dst):
            # Redirect destination beyond the per-turn host cap: refused, even if the
            # user named it.
            return False
        if dst != src and dst not in self._user_hosts and dst != self._nav_host:
            log_tool_redirect(tool, src, dst)
        if dst not in self._user_hosts:
            self._nav_link_hop = True
        self._nav_host = dst
        self._opened_hosts.add(dst)
        return True

    def grant_link_navigation(self, tool: str, from_host: str, to_host: str) -> None:
        """Host-only redirect grant (kept for callers without URLs); see ``allow_redirect_hop``."""
        self._grant_hop(tool, from_host, to_host)

    def note_redirect_chain(self, tool: str, urls: Iterable[str]) -> bool:
        """Validate a finished navigation's redirect chain (first URL .. final URL).

        Used when the browser followed redirects without consulting the route handler
        (Playwright routes only the first request of a chain). False means a hop broke
        the rule; the caller must discard the page (fail closed).
        """
        chain = [u for u in urls if u]
        for prev, cur in zip(chain, chain[1:]):
            if _canonical_nav_url(prev) == _canonical_nav_url(cur):
                continue
            if not self.allow_redirect_hop(tool, prev, cur):
                return False
        return True

    def may_request_host(self, host: str) -> bool:
        label = normalize_egress_host(host)
        return bool(label) and label in self.allowed_hosts()

"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re
from urllib.parse import quote, urlsplit, urlunsplit

from hearth_nb.egress_hosts import host_from_https_url, normalize_egress_host
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.research_url_policy import urls_from_user_text

_BARE_HOST = re.compile(
    r"\b((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,})\b",
    re.IGNORECASE,
)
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


def _navigation_url(url: str) -> str:
    """Compare the request URL without a fragment or an explicit default port."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").encode("idna").decode("ascii")
        port = parts.port
    except (ValueError, UnicodeError):
        return ""
    if not host or parts.scheme not in {"http", "https"} or parts.username is not None:
        return ""
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if parts.scheme == "https" else 80):
        authority = f"{authority}:{port}"
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~[]|")
    query = quote(parts.query, safe="/%?:@!$&()*+,;=-._~[]|")
    return urlunsplit((parts.scheme, authority, path, query, ""))


class BrowserHostScope:
    def __init__(self, *, user_turn_text: str) -> None:
        self._user_hosts = hosts_named_in_user_turn(user_turn_text)
        self._opened_hosts: set[str] = set()
        self._nav_url = ""
        self._nav_host: str | None = None
        self._document_url = ""

    def allowed_hosts(self) -> frozenset[str]:
        if self._document_url and self._nav_host:
            return self._user_hosts | {self._nav_host}
        return self._user_hosts

    def _within_host_cap(self, host: str) -> bool:
        return host in self._opened_hosts or len(self._opened_hosts) < MAX_BROWSER_HOSTS_PER_TURN

    def may_open_url(self, url: str) -> tuple[bool, str | None]:
        normalized = _navigation_url(url)
        host = host_from_https_url(normalized)
        if not host:
            return False, "TOOL_ERROR: browser requires an http(s) URL with a host"
        if not self._within_host_cap(host):
            return False, "TOOL_ERROR: browser exceeded the per-turn host limit"
        if host in self._user_hosts or (host in self._opened_hosts and normalized.startswith("https:")):
            return True, host
        return False, (
            f"TOOL_ERROR: host {host!r} was not named in the user's message and "
            "was not reached by following a link from an allowed page."
        )

    def note_open(self, url: str) -> str | None:
        ok, detail = self.may_open_url(url)
        if not ok:
            return detail
        self._nav_url = _navigation_url(url)
        return None

    def allow_top_level_request(self, url: str) -> bool:
        normalized = _navigation_url(url)
        host = host_from_https_url(normalized)
        if not host or normalized != self._nav_url or not self._within_host_cap(host):
            return False
        self._nav_host = host
        self._opened_hosts.add(host)
        self._document_url = normalized
        return True

    def allow_redirect_hop(self, from_url: str, to_url: str, *, tool: str = "browser_open") -> bool:
        source = _navigation_url(from_url)
        target = _navigation_url(to_url)
        src = host_from_https_url(source)
        dst = host_from_https_url(target)
        if not src or source != self._document_url or source != self._nav_url:
            return False
        if not dst or not self._within_host_cap(dst):
            return False
        if target.startswith("http:") and (source.startswith("https:") or dst not in self._user_hosts):
            return False
        if dst != src and dst not in self._user_hosts:
            log_tool_redirect(tool, src, dst)
        self._nav_url = target
        return True

    @staticmethod
    def note_redirect_chain(urls: list[str]) -> bool:
        """Each goto must produce a single request. Redirects are followed by open_url."""
        return len(urls) == 1 and bool(urls[0])

    def finish_open(self, *, success: bool) -> None:
        self._nav_url = ""
        if not success:
            self._document_url = ""

    def may_request_host(self, host: str) -> bool:
        label = normalize_egress_host(host)
        return bool(label) and label in self.allowed_hosts()

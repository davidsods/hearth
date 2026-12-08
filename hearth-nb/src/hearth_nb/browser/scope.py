"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re

from hearth_nb.egress_hosts import host_from_https_url, normalize_egress_host
from hearth_nb.egress_policy import log_tool_redirect
from hearth_nb.research_url_policy import urls_from_user_text

_BARE_HOST = re.compile(
    r"\b((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,})\b",
    re.IGNORECASE,
)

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


class BrowserHostScope:
    def __init__(self, *, user_turn_text: str) -> None:
        self._user_hosts = hosts_named_in_user_turn(user_turn_text)
        self._link_hosts: set[str] = set()
        self._current_host: str | None = None

    def allowed_hosts(self) -> frozenset[str]:
        return frozenset(self._user_hosts | self._link_hosts)

    def may_open_url(self, url: str) -> tuple[bool, str | None]:
        host = host_from_https_url(url)
        if not host:
            return False, "TOOL_ERROR: browser requires an http(s) URL with a host"
        if host in self.allowed_hosts():
            return True, host
        return False, (
            f"TOOL_ERROR: host {host!r} was not named in the user's message and "
            "was not reached by following a link from an allowed page."
        )

    def note_open(self, url: str) -> str | None:
        ok, detail = self.may_open_url(url)
        if not ok:
            return detail
        assert detail is not None
        self._current_host = detail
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
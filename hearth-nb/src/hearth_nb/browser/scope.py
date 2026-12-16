"""Per-turn browser egress host allowlist (HEA-227 / HEA-172)."""

from __future__ import annotations

import re
from ipaddress import IPv4Address, IPv6Address
from urllib.parse import quote, urlsplit, urlunsplit

import idna

from hearth_nb.egress_hosts import host_from_https_url, normalize_egress_host
from hearth_nb.egress_policy import log_tool_redirect

_USER_HOST = re.compile(
    r"(?P<url>https?://[^\s<>\"']+)|(?<![\w.。．｡-])(?P<host>(?:[\w-]+[.。．｡])+[\w-]+)",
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
        normalized = navigation_url(url)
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
        if not success:
            self._document_url = ""

    def may_request_host(self, host: str) -> bool:
        try:
            label = normalize_egress_host(_idna_host(host))
        except UnicodeError:
            return False
        return bool(label) and label in self.allowed_hosts()

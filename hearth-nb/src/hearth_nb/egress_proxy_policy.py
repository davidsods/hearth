"""Static allowlist policy for the egress CONNECT proxy (HEA-242; stdlib only)."""

from __future__ import annotations

from collections.abc import Iterable

from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_hosts import WEATHER_API_HOSTS
from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_policy import CHANNEL_EGRESS
from hearth_nb.egress_policy import USER_EGRESS_TOOLS

_BROWSER_TOOLS = frozenset({
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
})

_REDIRECT_TOOLS = frozenset({"search_web", "research_web_page"}) | _BROWSER_TOOLS


def granted_hosts_for_tool_open(tool: str, requested_hosts: Iterable[str]) -> frozenset[str] | None:
    """Hosts a tool span may use; ``None`` when the request is invalid."""
    if tool not in USER_EGRESS_TOOLS:
        return None
    if tool == "search_web":
        return frozenset(SEARCH_WEB_BACKEND_HOSTS)
    if tool == "weather_lookup":
        return frozenset(WEATHER_API_HOSTS)
    if tool in _BROWSER_TOOLS or tool == "research_web_page":
        hosts = {normalize_egress_host(item) for item in requested_hosts}
        granted = frozenset(host for host in hosts if host)
        return granted if granted else None
    return None


def granted_hosts_for_channel_open(channel: str, requested_hosts: Iterable[str]) -> frozenset[str] | None:
    if channel not in CHANNEL_EGRESS:
        return None
    if channel == "telegram":
        requested = {normalize_egress_host(item) for item in requested_hosts if str(item).strip()}
        if requested and not requested.issubset(TELEGRAM_API_HOSTS):
            return None
        return frozenset(TELEGRAM_API_HOSTS)
    return None


def redirect_host_permitted(tool: str, host: str) -> bool:
    if tool not in _REDIRECT_TOOLS:
        return False
    return bool(normalize_egress_host(host))
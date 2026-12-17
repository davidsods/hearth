"""Static CONNECT policy for the egress proxy (HEA-242; stdlib only).

The proxy process (outside Seatbelt) reads feature flags from its own environment.
CONNECT targets are decided only here; Unix-socket IPC is attribution bookkeeping.
"""

from __future__ import annotations

from dataclasses import dataclass

from hearth_nb.browser.flags import nb_browser_enabled
from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import TAVILY_SEARCH_HOSTS
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_hosts import WEATHER_API_HOSTS
from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_policy import CHANNEL_EGRESS
from hearth_nb.egress_policy import user_egress_tool_allowed
from hearth_nb.prompts.loader import web_research_enabled_from_env
from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.egress_hosts import GOOGLE_CONNECT_HOSTS
from hearth_nb.tavily_search import tavily_enabled

_BROWSER_TOOLS = frozenset({
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
})

_RESEARCH_TOOLS = frozenset({"research_web_page"})


def research_redirect_tool_names() -> frozenset[str]:
    return _RESEARCH_TOOLS


def browser_redirect_tool_names() -> frozenset[str]:
    return _BROWSER_TOOLS


def static_connect_allowlist_hosts() -> frozenset[str]:
    """Hosts always eligible when flags allow (telegram, weather, search backends)."""
    hosts: set[str] = set(TELEGRAM_API_HOSTS) | set(WEATHER_API_HOSTS)
    if web_research_enabled_from_env():
        hosts |= set(SEARCH_WEB_BACKEND_HOSTS)
        if not tavily_enabled():
            hosts -= set(TAVILY_SEARCH_HOSTS)
    if nb_google_connect_enabled():
        hosts |= set(GOOGLE_CONNECT_HOSTS)
    return frozenset(normalize_egress_host(h) for h in hosts if normalize_egress_host(h))


@dataclass(frozen=True)
class ConnectVerdict:
    allowed: bool
    static_baseline: bool
    unattributed: bool
    reason: str


def evaluate_connect_destination(
    hostname: str,
    *,
    has_active_span: bool,
    research_redirect_hosts: frozenset[str],
    browser_redirect_hosts: frozenset[str],
) -> ConnectVerdict:
    label = normalize_egress_host(hostname)
    if not label:
        return ConnectVerdict(False, False, True, "invalid-host")

    static = static_connect_allowlist_hosts()
    if label in static:
        return ConnectVerdict(
            True,
            True,
            not has_active_span,
            "static-baseline",
        )

    if web_research_enabled_from_env() and label in research_redirect_hosts:
        return ConnectVerdict(
            True,
            False,
            not has_active_span,
            "research-dynamic",
        )

    if nb_browser_enabled() and label in browser_redirect_hosts:
        return ConnectVerdict(
            True,
            False,
            not has_active_span,
            "browser-dynamic",
        )

    return ConnectVerdict(False, False, True, "policy-deny")


def ipc_tool_span_valid(tool: str) -> bool:
    return user_egress_tool_allowed(tool)


def ipc_channel_span_valid(channel: str) -> bool:
    return channel in CHANNEL_EGRESS

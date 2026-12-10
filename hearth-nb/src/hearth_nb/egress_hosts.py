"""Declared egress hosts for web tools (HEA-161; stdlib only)."""

from __future__ import annotations

from urllib.parse import urlparse

# Hostnames ddgs/primp (MIT) and HTML fallbacks may contact for search_web.
TELEGRAM_API_HOSTS: frozenset[str] = frozenset({
    "api.telegram.org",
})

# Open-Meteo keyless APIs (HEA-85; data CC-BY 4.0).
WEATHER_API_HOSTS: frozenset[str] = frozenset({
    "api.open-meteo.com",
    "geocoding-api.open-meteo.com",
})

# Explicit ddgs backends only (no ``auto`` — it can reach undeclared hosts).
SEARCH_WEB_DDGS_BACKENDS: tuple[str, ...] = ("duckduckgo", "yahoo", "brave")

SEARCH_WEB_DDGS_BACKEND_HOSTS: dict[str, frozenset[str]] = {
    "duckduckgo": frozenset({
        "duckduckgo.com",
        "html.duckduckgo.com",
    }),
    "yahoo": frozenset({
        "search.yahoo.com",
    }),
    "brave": frozenset({
        "search.brave.com",
    }),
}

TAVILY_SEARCH_HOSTS: frozenset[str] = frozenset({"api.tavily.com"})

# Google daemon egress (HEA-258; flag-gated). Consent UI runs in the user's browser — not the daemon.
GOOGLE_OAUTH_EGRESS_HOSTS: frozenset[str] = frozenset({"oauth2.googleapis.com"})
GOOGLE_API_EGRESS_HOSTS: frozenset[str] = frozenset({
    "gmail.googleapis.com",
    "www.googleapis.com",
})
GOOGLE_CONNECT_HOSTS: frozenset[str] = GOOGLE_OAUTH_EGRESS_HOSTS | GOOGLE_API_EGRESS_HOSTS

SEARCH_WEB_BACKEND_HOSTS: frozenset[str] = frozenset(
    host for hosts in SEARCH_WEB_DDGS_BACKEND_HOSTS.values() for host in hosts
) | TAVILY_SEARCH_HOSTS


def normalize_egress_host(label: str) -> str:
    text = label.strip().lower().rstrip(".")
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text


def host_from_https_url(url: str) -> str | None:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return normalize_egress_host(parsed.hostname)

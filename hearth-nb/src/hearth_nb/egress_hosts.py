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

SEARCH_WEB_BACKEND_HOSTS: frozenset[str] = frozenset({
    "duckduckgo.com",
    "html.duckduckgo.com",
    "search.brave.com",
    "search.yahoo.com",
    "www.startpage.com",
    "www.mojeek.com",
    "en.wikipedia.org",
    "grokipedia.com",
    "api.tavily.com",
})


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

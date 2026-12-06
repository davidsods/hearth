"""Allowlist for research_web_page — user URLs and search_web results only."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)


def normalize_research_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((parsed.scheme.lower(), netloc, path, parsed.query, ""))


def research_url_from_tool_arguments(tool_name: str, arguments: Any) -> str:
    if tool_name != "research_web_page":
        return ""
    url: str | None = None
    if isinstance(arguments, dict):
        raw = arguments.get("url") or arguments.get("URL")
        if isinstance(raw, str):
            url = raw
    elif isinstance(arguments, str) and arguments.strip():
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            raw = parsed.get("url") or parsed.get("URL")
            if isinstance(raw, str):
                url = raw
    if not url:
        return ""
    try:
        return normalize_research_url(url)
    except ValueError:
        return url.strip().rstrip(".,);]")


def urls_from_user_text(text: str) -> set[str]:
    found: set[str] = set()
    for match in _URL_IN_TEXT.finditer(text):
        raw = match.group(0).rstrip(".,);]")
        try:
            found.add(normalize_research_url(raw))
        except ValueError:
            continue
    return found
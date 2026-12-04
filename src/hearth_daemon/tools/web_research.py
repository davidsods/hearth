"""Sandboxed HTTP fetch for web research — size/URL limits, no code execution."""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from hearth_daemon.web_citations import note_fetched_title

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 512_000
DEFAULT_TIMEOUT_SEC = 15.0
MAX_REDIRECTS = 5
USER_AGENT = "Hearth/0.3 local-assistant-research"

_BLOCK_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


class WebResearchError(ValueError):
    """User-facing or policy error for web research."""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip = False
        elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "tr"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._chunks.append(data)

    def text(self) -> str:
        raw = "".join(self._chunks)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def _hostname_resolves_to_blocked(host: str) -> bool:
    if not host:
        return True
    lowered = host.lower().strip(".")
    if lowered == "localhost":
        return True
    try:
        for family, _, _, _, sockaddr in socket.getaddrinfo(host, None):
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            ip = ipaddress.ip_address(sockaddr[0])
            for net in _BLOCK_NETS:
                if ip in net:
                    return True
    except socket.gaierror:
        return False
    return False


def validate_research_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise WebResearchError("Only http and https URLs are allowed for web research.")
    if not parsed.netloc:
        raise WebResearchError("URL must include a host.")
    if _hostname_resolves_to_blocked(parsed.hostname or ""):
        raise WebResearchError("URL resolves to a private or local address (blocked).")
    return url.strip()


def html_to_text(content: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(content)
    except Exception:
        return content[:8000]
    return parser.text()


_HTML_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _html_title(content: str) -> str:
    match = _HTML_TITLE.search(content or "")
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()


def extract_article(content: str) -> tuple[str, str]:
    """Return (title, text) with trafilatura (Apache-2.0) as the only article extractor.

    The stdlib tag stripper runs only when trafilatura returns nothing (tiny or
    non-article HTML). readability-lxml and newspaper are not added.
    """
    title = _html_title(content)
    text = ""
    try:
        from trafilatura import extract
        from trafilatura.metadata import extract_metadata

        extracted = extract(
            content,
            include_comments=False,
            include_tables=False,
            favor_recall=True,
            deduplicate=True,
        )
        if extracted and extracted.strip():
            text = extracted.strip()
        meta = extract_metadata(content)
        if meta is not None and getattr(meta, "title", None):
            title = str(meta.title).strip() or title
    except Exception:
        logger.info("trafilatura extract failed; using tag stripper")
    if not text:
        text = html_to_text(content)
    return title, text


async def fetch_page_text(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    client: httpx.AsyncClient | None = None,
) -> str:
    """
    Fetch a page and return plain text (HTML stripped). No JavaScript execution.

    Raises WebResearchError on policy violations; httpx errors on network failure.
    """
    safe_url = validate_research_url(url)
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
        )
    try:
        async with client.stream("GET", safe_url) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                # Bounded read: keep the first max_bytes and stop. Most modern pages are
                # >512KB of HTML, so rejecting them made nearly every news/sports page
                # unreadable (PIP-54); the visible text is near the top anyway.
                room = max_bytes - total
                if room <= 0:
                    break
                chunks.append(chunk[:room])
                total += min(len(chunk), room)
                if total >= max_bytes:
                    break
            raw = b"".join(chunks)
            ctype = (resp.headers.get("content-type") or "").lower()
            text = raw.decode(resp.encoding or "utf-8", errors="replace")
            if "html" in ctype or text.lstrip().startswith("<"):
                title, text = extract_article(text)
                if title:
                    note_fetched_title(safe_url, title)
            if len(text) > 12_000:
                text = text[:12_000] + "\n… [truncated]"
            return text or "(empty page)"
    finally:
        if owns_client:
            await client.aclose()
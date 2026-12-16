"""Playwright network policy for read-only browser slice 1 (HEA-227).

Subresources (images, CSS, scripts, fonts) load only when the target host is
user-named or serves the active main-frame document. Main-frame redirects are
returned to the backend for authorization before it starts the next request.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlparse

from hearth_nb.browser.egress_log import log_browser_request_host
from hearth_nb.browser.scope import READ_ONLY_NAVIGATION_REFUSAL, BrowserHostScope
from hearth_nb.egress_hosts import host_from_https_url

logger = logging.getLogger(__name__)

# Abort these resource types unconditionally (read-only slice 1).
_BLOCKED_RESOURCE_TYPES = frozenset({"websocket", "eventsource", "media", "other"})

# Allowed only when the request host is in scope.
_ALLOWED_HOST_SCOPED_TYPES = frozenset({"document", "stylesheet", "image", "font", "script"})


def _is_about_blank(url: str) -> bool:
    text = (url or "").strip().lower()
    if text in {"about:blank", "about:blank/"}:
        return True
    parsed = urlparse(text)
    return parsed.scheme == "about" and (parsed.path or "").strip("/") == "blank"


def _request_scheme_allowed_when_scoped(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme in {"http", "https"}:
        return bool(parsed.hostname)
    return _is_about_blank(url)


def resource_type_label(request: Any) -> str:
    raw = getattr(request, "resource_type", None)
    if raw is None:
        return ""
    return str(raw).strip().lower()


def should_abort_request(
    request: Any,
    *,
    scope: BrowserHostScope | None,
) -> str | None:
    """Return a short reason if the request must not proceed, else None."""
    method = str(getattr(request, "method", "GET") or "GET").upper()
    if method != "GET":
        return "non_get"

    rtype = resource_type_label(request)
    if rtype in _BLOCKED_RESOURCE_TYPES:
        return f"blocked_type:{rtype}"
    if rtype not in _ALLOWED_HOST_SCOPED_TYPES:
        return f"unknown_type:{rtype or '?'}"


async def dispatch_browser_route(
    route: Any,
    request: Any,
    *,
    scope: BrowserHostScope | None,
    tool: str,
    record_redirect: Callable[[Any, str], None],
) -> None:
    deny = should_abort_request(request, scope=scope)
    if deny == "non_get":
        await route.fulfill(status=403, body=READ_ONLY_NAVIGATION_REFUSAL)
        return
    if deny is not None:
        await route.abort("blockedbyclient")
        return

    req_url = str(getattr(request, "url", "") or "")

    if _is_about_blank(req_url):
        await route.continue_()
        return
    if scope is None or not _request_scheme_allowed_when_scoped(req_url):
        await route.abort("blockedbyclient")
        return

    host = host_from_https_url(req_url)
    try:
        main_frame = request.is_navigation_request() and request.frame.parent_frame is None
    except Exception:  # Playwright may not have a frame for an early navigation.
        await route.abort("blockedbyclient")
        return
    if main_frame:
        if not host or not scope.allow_top_level_request(req_url):
            await route.abort("blockedbyclient")
            return
        log_browser_request_host(tool, host)
        try:
            response = await route.fetch(max_redirects=0)
            location = response.headers.get("location")
            if 300 <= response.status < 400 and location:
                record_redirect(request, urljoin(req_url, location))
                await route.fulfill(status=200, content_type="text/html", body="")
            else:
                await route.fulfill(response=response)
        except Exception:  # A failed fetch must terminate the pending goto.
            await route.abort("failed")
        return
    if not host or not scope.may_request_host(host):
        await route.abort("blockedbyclient")
        return
    log_browser_request_host(tool, host)
    await route.continue_()


async def close_unexpected_page(page: Any, *, primary_page: Any | None) -> None:
    if primary_page is not None and page is primary_page:
        return
    logger.info("HEA-227: closing unexpected browser popup or new tab (slice 1)")
    try:
        await page.close()
    except Exception:
        logger.debug("popup close failed", exc_info=True)


async def cancel_browser_download(download: Any) -> None:
    logger.info("HEA-227: cancelling browser download (slice 1 read-only)")
    try:
        await download.cancel()
    except Exception:
        logger.debug("download cancel failed", exc_info=True)

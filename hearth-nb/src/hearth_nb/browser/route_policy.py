"""Playwright network policy for read-only browser slice 1 (HEA-227).

Subresources (images, CSS, scripts, fonts) load only when the target host is
already in the per-turn allowlist (user-named or redirect-granted). Third-party
subresources are aborted — no CDN allowlist in slice 1.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from hearth_nb.browser.egress_log import log_browser_request_host
from hearth_nb.browser.scope import READ_ONLY_NAVIGATION_REFUSAL, BrowserHostScope
from hearth_nb.egress_hosts import host_from_https_url

logger = logging.getLogger(__name__)

# Abort these resource types unconditionally (read-only slice 1).
_BLOCKED_RESOURCE_TYPES = frozenset({"websocket", "eventsource", "media", "other"})

# Allowed only when the request host is in scope (after redirect grants).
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


def apply_redirect_grants(request: Any, scope: BrowserHostScope, tool: str) -> None:
    """Walk Playwright's redirect chain and widen the host allowlist per hop."""
    current = request
    prev = getattr(current, "redirected_from", None)
    while prev is not None:
        from_host = host_from_https_url(str(getattr(prev, "url", "") or ""))
        to_host = host_from_https_url(str(getattr(current, "url", "") or ""))
        if from_host and to_host:
            scope.grant_link_navigation(tool, from_host, to_host)
        current = prev
        prev = getattr(current, "redirected_from", None)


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
) -> None:
    deny = should_abort_request(request, scope=scope)
    if deny == "non_get":
        await route.fulfill(status=403, body=READ_ONLY_NAVIGATION_REFUSAL)
        return
    if deny is not None:
        await route.abort("blockedbyclient")
        return

    req_url = str(getattr(request, "url", "") or "")

    if scope is not None:
        apply_redirect_grants(request, scope, tool)
        if not _request_scheme_allowed_when_scoped(req_url):
            await route.abort("blockedbyclient")
            return
        if _is_about_blank(req_url):
            await route.continue_()
            return
        host = host_from_https_url(req_url)
        if not host or not scope.may_request_host(host):
            await route.abort("blockedbyclient")
            return
        log_browser_request_host(tool, host)
        await route.continue_()
        return

    host = host_from_https_url(req_url)
    if host:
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
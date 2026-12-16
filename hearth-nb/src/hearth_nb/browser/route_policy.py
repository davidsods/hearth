"""Playwright network policy for read-only browser slice 1 (HEA-227).

Subresources (images, CSS, scripts, fonts) load only when the target host is
already in the per-turn allowlist (user-named, or the active top-level document's
host). Third-party subresources are aborted — no CDN allowlist in slice 1.
Top-level (main-frame) requests are checked by ``BrowserHostScope`` (HEA-285).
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


def _redirect_chain(request: Any) -> list[Any]:
    """Requests of a redirect chain, first request .. ``request``."""
    chain = [request]
    prev = getattr(request, "redirected_from", None)
    while prev is not None and len(chain) < 32:
        chain.append(prev)
        prev = getattr(prev, "redirected_from", None)
    chain.reverse()
    return chain


def is_main_frame_navigation(request: Any) -> bool:
    """True for a top-level document request (HEA-285).

    Unknown shapes count as top-level, so they get the stricter top-level checks.
    """
    if resource_type_label(request) != "document":
        return False
    is_nav = getattr(request, "is_navigation_request", None)
    if callable(is_nav):
        try:
            if not is_nav():
                return False
        except Exception:  # noqa: BLE001
            pass
    try:
        frame = getattr(request, "frame", None)
    except Exception:  # noqa: BLE001
        return True
    if frame is None:
        return True
    return getattr(frame, "parent_frame", None) is None


def apply_redirect_grants(request: Any, scope: BrowserHostScope, tool: str) -> bool:
    """Check a top-level request and its redirect chain against the scope.

    The first request must be an allowed top-level navigation; each later hop must
    pass ``BrowserHostScope.allow_redirect_hop`` (cap, https, link-hop downgrade).
    Returns False when any step is refused (the request must be aborted).
    """
    chain = _redirect_chain(request)
    first = str(getattr(chain[0], "url", "") or "")
    if not scope.allow_top_level_request(first):
        return False
    for prev, cur in zip(chain, chain[1:]):
        prev_url = str(getattr(prev, "url", "") or "")
        cur_url = str(getattr(cur, "url", "") or "")
        if not scope.allow_redirect_hop(tool, prev_url, cur_url):
            return False
    return True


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
        if not _request_scheme_allowed_when_scoped(req_url):
            await route.abort("blockedbyclient")
            return
        if _is_about_blank(req_url):
            await route.continue_()
            return
        # HEA-285: every top-level hop is checked before it is sent (exact authorized
        # URL for non-user-named hosts, per-turn host cap, https on link hops).
        if is_main_frame_navigation(request) and not apply_redirect_grants(request, scope, tool):
            await route.abort("blockedbyclient")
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
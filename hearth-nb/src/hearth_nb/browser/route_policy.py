"""Playwright network policy for read-only browser slice 1 (HEA-227).

Static subresources load only when the target host is
user-named or serves the active main-frame document, and their redirects stay
on the original request origin. Main-frame redirects are returned to the
backend for authorization before it starts the next request. Opt-in data
requests get a bounded anonymous window on the primary document's origin.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
from weakref import WeakKeyDictionary

from hearth_nb.browser.egress_log import (
    log_browser_page_fetch,
    log_browser_request_host,
)
from hearth_nb.browser.evidence import LINK_PRIVATE
from hearth_nb.browser.handoff import SIGN_IN_FRAME, is_sign_in_path, navigation_barrier
from hearth_nb.browser.private_hosts import host_name_is_public, host_reach
from hearth_nb.browser.scope import (
    MAX_REDIRECT_HOPS,
    READ_ONLY_NAVIGATION_REFUSAL,
    BrowserHostScope,
    navigation_url,
)
from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.flags import flag_env_value
from hearth_nb.secret_redaction import register_url_path_secret
from hearth_nb.watch.privacy import url_has_credentials

logger = logging.getLogger(__name__)

# Abort these resource types unconditionally (read-only slice 1).
_BLOCKED_RESOURCE_TYPES = frozenset({"websocket", "eventsource", "media", "other"})

# Allowed only when the request host is in scope.
_ALLOWED_HOST_SCOPED_TYPES = frozenset({"document", "stylesheet", "image", "font", "script"})


_DATA_TYPES = frozenset({"fetch", "xhr"})
_DATA_EGRESS_FLAG = "HEARTH_NB_BROWSER_SAME_ORIGIN_DATA_ENABLED"
_MAX_DATA_HOPS = 12
_DATA_WINDOW_SECONDS = 2.0


@dataclass
class _DataWindow:
    origin: tuple[str, str]
    deadline: float
    remaining: int = _MAX_DATA_HOPS


# Only a successfully routed primary document can start a window.
_data_windows: WeakKeyDictionary[BrowserHostScope, _DataWindow] = WeakKeyDictionary()


def _redirect_target(url: str, location: str) -> str:
    location = location.strip()
    if not location:
        return ""
    path, *suffix = re.split(r"([?#])", location, maxsplit=1)
    path = path.replace("\\", "/")
    if path.startswith("//"):
        path = "//" + path.lstrip("/")
    location = path + "".join(suffix)
    try:
        parts = urlsplit(location)
        if (parts.scheme or location.startswith("//")) and not parts.netloc:
            return ""
    except ValueError:
        return ""
    base = urlsplit(url)
    path, query = parts.path, parts.query
    if not parts.netloc:
        # Let navigation_url handle both literal and percent-encoded dot segments.
        if not path:
            path = base.path
            if "?" not in location.partition("#")[0]:
                query = base.query
        elif not path.startswith("/"):
            path = base.path.rpartition("/")[0] + "/" + path
    resolved = urlunsplit((parts.scheme or base.scheme, parts.netloc or base.netloc, path, query, ""))
    target = navigation_url(resolved)
    if target and "#" in location:
        target += "#" + parts.fragment
    return target


def _mask_moved_redirect_credentials(source: str, target: str) -> None:
    source_parts = urlsplit(source)
    target_path = unquote(urlsplit(target).path)
    for name, value in parse_qsl(source_parts.query.replace(";", "&")):
        if value not in target_path:
            continue
        parameter = source_parts._replace(path="", query=urlencode([(name, value)]))
        if name.casefold() in {"state", "code_verifier"} or url_has_credentials(parameter):
            register_url_path_secret(value)


def resource_type_label(request: Any) -> str:
    raw = getattr(request, "resource_type", None)
    if raw is None:
        return ""
    return str(raw).strip().lower()


def should_abort_request(
    request: Any,
    *,
    scope: BrowserHostScope | None,
    allow_data: bool = False,
) -> str | None:
    """Return a short reason if the request must not proceed, else None."""
    method = str(getattr(request, "method", "GET") or "GET").upper()
    if method != "GET":
        return "non_get"

    rtype = resource_type_label(request)
    if rtype in _BLOCKED_RESOURCE_TYPES:
        return f"blocked_type:{rtype}"
    if allow_data and rtype in _DATA_TYPES:
        return None
    if rtype not in _ALLOWED_HOST_SCOPED_TYPES:
        return f"unknown_type:{rtype or '?'}"


async def dispatch_browser_route(
    route: Any,
    request: Any,
    *,
    scope: BrowserHostScope | None,
    tool: str,
    navigation_frame: Any,
    record_redirect: Callable[[Any, str], None],
    scope_active: Callable[[], bool] = lambda: True,
    primary_frame: Any = None,
    signed_in_profile: bool = False,
    block_scripts: bool = False,
    script_navigation: Callable[[str], str] | None = None,
) -> None:
    allow_data = (
        scope is not None and not signed_in_profile and not block_scripts and scope.reading
        and flag_env_value(_DATA_EGRESS_FLAG)
    )
    data_request = allow_data and resource_type_label(request) in _DATA_TYPES
    deny = should_abort_request(request, scope=scope, allow_data=allow_data)
    if deny == "non_get":
        with suppress(Exception):  # Playwright may not have a frame for an early navigation.
            if scope and scope.actions_enabled and request.frame is primary_frame is not navigation_frame:
                return await route.abort("aborted")  # HEA-607: keep the loaded page.
        await route.fulfill(status=403, body=READ_ONLY_NAVIGATION_REFUSAL)
        return
    if deny is not None:
        await route.abort("blockedbyclient")
        return

    req_url = str(getattr(request, "url", "") or "")

    if req_url.lower().rstrip("/") == "about:blank":  # Local browser document, no network fetch.
        await route.continue_()
        return
    current = navigation_url(req_url)
    host = host_from_https_url(current)
    # HEA-292: session cookies must never leave over plain HTTP, including redirect hops.
    if signed_in_profile and not current.startswith("https:"):
        await route.abort("blockedbyclient")
        return
    if scope is None or scope.handoff or not host:
        await route.abort("blockedbyclient")
        return

    try:
        navigation = request.is_navigation_request()
        frame = request.frame if navigation or data_request else None
    except Exception:  # Playwright may not have a frame for an early navigation.
        await route.abort("blockedbyclient")
        return
    main_frame = navigation and frame is not None and frame.parent_frame is None

    async def abort_blocked_navigation(url: str) -> None:
        try:
            if not scope.actions_enabled or not scope_active() or primary_frame is None or frame is None or main_frame:
                return
            if resource_type_label(request) != "document" or not is_sign_in_path(urlsplit(url).path):
                return
            ancestor = frame.parent_frame
            while ancestor is not None and ancestor is not primary_frame:
                ancestor = ancestor.parent_frame
            if ancestor is primary_frame:
                # Only the primary document's origin is needed in the reply.
                scope.stop(primary_frame.url, SIGN_IN_FRAME, origin_only=True)
        finally:
            await route.abort("blockedbyclient")

    if main_frame:
        if frame is not navigation_frame or not scope.allow_top_level_request(req_url):
            # HEA-607: "aborted" keeps a loaded page on screen, but it would hang one that is still loading.
            reason = "blockedbyclient" if frame is navigation_frame else "aborted"
            if (script_navigation and frame is primary_frame is navigation_frame and scope_active()
                    and resource_type_label(request) == "document" and request.redirected_from is None):
                reason = script_navigation(current)
            await route.abort(reason)
            return
        _data_windows.pop(scope, None)
    elif not scope.may_request_host(host):
        await abort_blocked_navigation(current)
        return

    original_origin = urlsplit(current)[:2]
    fetch_options: dict[str, Any] = {"max_redirects": 0}
    window = None
    clock = asyncio.get_running_loop().time
    if data_request:
        window = _data_windows.get(scope)
        accept = request.headers.get("accept", "*/*")
        if (
            window is None or primary_frame is None or frame is not primary_frame
            or original_origin != window.origin
            or "text/event-stream" in accept.lower() or request.post_data_buffer is not None
        ):
            return await route.abort("blockedbyclient")
        # An explicit empty Cookie header prevents Playwright's API transport
        # from applying the browser context's cookie jar, even on redirects.
        fetch_options.update(url=current, headers={"accept": accept, "cookie": ""})

    def data_window_active() -> bool:
        return (
            window is not None and not scope.handoff and scope_active()
            and _data_windows.get(scope) is window
            and clock() < window.deadline
            # A same-document history update can change the URL before the
            # page fetches. A routed top-level navigation retires the window.
            and urlsplit(navigation_url(primary_frame.url))[:2] == window.origin
        )

    try:
        for hop in range(MAX_REDIRECT_HOPS + 1):
            if scope.handoff or not scope_active():
                return await route.abort("blockedbyclient")
            if signed_in_profile or (scope.actions_enabled and not main_frame):
                if step := navigation_barrier(current, signed_in_profile=signed_in_profile):
                    if main_frame:
                        scope.stop(current, step, origin_only=True)
                    return await abort_blocked_navigation(current)
            if window is not None:
                if not data_window_active() or window.remaining <= 0:
                    return await route.abort("blockedbyclient")
                window.remaining -= 1  # Reserve the hop before yielding to other routes.
                async with asyncio.timeout_at(window.deadline):
                    reach = await host_reach(host)
                if reach != "public" or not data_window_active():
                    return await route.abort("blockedbyclient")
                fetch_options["timeout"] = max(1, int((window.deadline - clock()) * 1000))
            elif not scope.user_named_host(host) and (reach := await host_reach(host)) != "public":
                if main_frame and reach == "private":
                    scope.open_failure = LINK_PRIVATE
                return await route.abort("blockedbyclient")
            if scope.handoff or not scope_active():  # The lookup may have outlived this page.
                return await route.abort("blockedbyclient")
            log_browser_request_host(tool, host)
            async with asyncio.timeout_at(window.deadline if window is not None else None):
                if main_frame:
                    log_browser_page_fetch(host)
                response = await route.fetch(**fetch_options)
            try:
                if window is not None and (
                    not data_window_active()
                    or response.headers.get("content-type", "").lower().startswith("text/event-stream")
                ):
                    return await route.abort("blockedbyclient")
                if not 300 <= response.status < 400:
                    # Playwright's APIResponse.headers uses lowercase names.
                    response_headers = response.headers
                    csp_name = "content-security-policy"
                    connect = "'none'"
                    if (
                        allow_data and main_frame and frame is primary_frame
                        and 200 <= response.status < 300 and host_name_is_public(host)
                    ):
                        connect = "'self'"
                        _data_windows[scope] = _DataWindow(original_origin, clock() + _DATA_WINDOW_SECONDS)
                    csp = f"connect-src {connect}; worker-src 'none'"
                    if block_scripts:
                        csp += "; script-src 'none'"
                    if csp_name in response_headers:
                        csp = f"{response_headers[csp_name]}, {csp}"
                    response_headers[csp_name] = csp
                    await route.fulfill(response=response, headers=response_headers)
                    return
                target = _redirect_target(current, response.headers.get("location", ""))
                next_host = host_from_https_url(target)
                if signed_in_profile and target and not target.startswith("https:"):
                    await route.abort("blockedbyclient")
                    return
                if not next_host:
                    await route.abort("blockedbyclient")
                    return
                if main_frame:
                    record_redirect(request, target)
                    await route.fulfill(status=200, content_type="text/html", body="")
                    return
                if (
                    hop == MAX_REDIRECT_HOPS
                    or not scope.may_request_host(next_host)
                    or (current.startswith("https:") and target.startswith("http:"))
                    # Chromium commits a fulfilled body at the original request URL.
                    or urlsplit(target)[:2] != original_origin
                ):
                    await abort_blocked_navigation(target)
                    return
            finally:
                with suppress(Exception):  # The context may close before disposal.
                    await response.dispose()
            if hop == 0 and window is None:
                # Recompute the destination's cookies and Host in the request context.
                origin_headers = {"host", "cookie", "authorization", "proxy-authorization"}
                headers = {"accept": "*/*"}
                headers.update({
                    name: value for name, value in request.headers.items()
                    if name.lower() not in origin_headers
                })
                fetch_options["headers"] = headers
            current, host = target, next_host
            fetch_options["url"] = current
    except Exception:  # A failed fetch must terminate the pending route.
        await route.abort("failed")


async def dispatch_takeover_route(
    route, request, *, page, origin, entry_url, record_redirect, active,
    consume_form_post: Callable[[str, int], str | None] | None = None,
) -> None:
    try:
        method = request.method
        request_url = request.url
        # Revoke on the first matching POST even when a later route check blocks it.
        destination = None
        if method == "POST" and consume_form_post:
            destination = consume_form_post(request_url, len(request.post_data_buffer or b""))
        host = host_from_https_url(url := navigation_url(request_url))
        frame = request.frame
        navigation = frame is page.main_frame and request.is_navigation_request()
        resource_type = resource_type_label(request)
        if (frame.page is not page or not host or not url.startswith("https://") or urlsplit(url).netloc != origin
                or resource_type not in _ALLOWED_HOST_SCOPED_TYPES
                or (entry_url and navigation and url != entry_url)
                or not active()):
            return await route.abort("blockedbyclient")
        fetch_options = {"max_redirects": 0, "timeout": 25_000}
        if method == "POST" and destination:
            if resource_type != "document" or not navigation or entry_url or request.redirected_from is not None:
                return await route.abort("blockedbyclient")
            url = navigation_url(destination)
            if not url.startswith("https://") or urlsplit(url).netloc != origin or not active():
                return await route.abort("blockedbyclient")
            # The marker only travels between Chromium and Hearth. Keep the native body opaque.
            fetch_options["url"] = destination
        elif method != "GET":
            return await route.abort("blockedbyclient")
        with user_egress_tool("browser_open", declared_hosts=(host,)):
            log_browser_request_host("browser_open", host)
            response = await route.fetch(**fetch_options)
        try:
            if not active():
                return await route.abort("blockedbyclient")
            if not 300 <= response.status < 400:
                headers = response.headers
                csp = "content-security-policy"
                headers[csp] = ", ".join(filter(None, (headers.get(csp), "connect-src 'none'; worker-src 'none'")))
                return await route.fulfill(response=response, headers=headers)
            target = _redirect_target(url, response.headers.get("location", ""))
            # A native 3xx would let Chromium follow subsequent hops outside Playwright routing.
            statuses = {301, 302, 303, 307, 308} if entry_url else {301, 302, 303}
            if navigation and urlsplit(target)[:2] == urlsplit(url)[:2] and response.status in statuses:
                _mask_moved_redirect_credentials(url, target)
                if entry_url:
                    record_redirect(request, target)
                    return await route.fulfill(status=200, content_type="text/html", body="")
                return await route.fulfill(status=200, headers={"refresh": f"0; url={target}"})
            await route.abort("blockedbyclient")
        finally:
            with suppress(Exception):
                await response.dispose()
    except Exception:
        await route.abort("failed")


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

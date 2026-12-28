"""Read a page without Chromium when it isn't installed (HEA-608)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hearth_nb.browser.egress_log import log_browser_request_host
from hearth_nb.browser.evidence import PAGE_NO_BROWSER, page_failure
from hearth_nb.browser.scope import navigation_url
from hearth_nb.egress_hosts import host_from_https_url

if TYPE_CHECKING:
    from hearth_nb.browser.scope import BrowserHostScope

_MAX_HTML_CHARS = 512_000


def chromium_missing(exc: BaseException) -> bool:
    return "executable doesn't exist" in str(exc).lower()


async def fetch_without_browser(url: str, *, tool: str, scope: BrowserHostScope) -> tuple[str, str] | None:
    """The page's address and markup, or None with the reason in ``scope.open_failure``.

    The ordinary reader refuses private addresses and checks every redirect. It can't fill in or click anything.
    """
    from hearth_nb.web_search_runtime import fetch_https_page_result

    if scope.edits_requested or not scope.allow_top_level_request(url):
        scope.open_failure = PAGE_NO_BROWSER
        return None
    log_browser_request_host(tool, host_from_https_url(url) or "")
    result = await fetch_https_page_result(url, max_bytes=_MAX_HTML_CHARS)
    if not result.ok:
        # Without a status, the page may only have needed the browser, so don't blame the site.
        scope.open_failure = page_failure(result.status_code) if (result.status_code or 0) >= 400 else PAGE_NO_BROWSER
        return None
    final = navigation_url(result.final_url or url)
    if final != navigation_url(url) and not (
        scope.allow_redirect_hop(url, final, tool=tool) and scope.allow_top_level_request(final)
    ):
        scope.open_failure = scope.open_failure or PAGE_NO_BROWSER
        return None
    if final != navigation_url(url):
        log_browser_request_host(tool, host_from_https_url(final) or "")
    return final, result.text

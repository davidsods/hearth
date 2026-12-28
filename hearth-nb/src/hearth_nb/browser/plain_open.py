"""Read a page without Chromium: when it isn't installed (HEA-608), or before starting it (HEA-654)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from hearth_nb.browser.egress_log import log_browser_request_host
from hearth_nb.browser.evidence import PAGE_NO_BROWSER, page_failure
from hearth_nb.browser.scope import navigation_url
from hearth_nb.egress_hosts import host_from_https_url

if TYPE_CHECKING:
    from hearth_nb.browser.scope import BrowserHostScope

_MAX_HTML_CHARS = 512_000
READER_MAX_HTML_CHARS = 2_000_000  # Some recipe and shop pages carry over 512 KB before their main text ends.
_MIN_READER_CHARS = 80
# Words that say nothing about what the user is looking for.
_ASKING = re.compile(
    r"\b(?:what|when|where|which|who|how|much|many|long|does|this|that|they|them|their|there|with|from|have|about|"
    r"need|needs|says|said|into|before|after|please|thanks|know|want|give|your|will|would|could|should|information|"
    r"details?|answer|question)\b", re.IGNORECASE,
)


def reads_plainly_first(scope: BrowserHostScope) -> bool:
    """HEA-654: the user asked about a site without naming the browser, so today's reader goes first."""
    from hearth_nb.turn_policy import user_message_wants_browser_read_turn_no_url

    return scope.site_links and not (
        scope.edits_requested or scope.signed_in_profile or user_message_wants_browser_read_turn_no_url(scope.request)
    )


def reader_text_is_enough(html: str, text: str, link_labels: str, request: str) -> bool:
    """False when the page seems to need its scripts to show what the user asked about."""
    from hearth_nb.browser.long_page import request_topic
    from hearth_nb.browser.page_scripts import is_placeholder

    if len(text) < _MIN_READER_CHARS or is_placeholder(text):
        return "<script" not in html.lower() and bool(text)
    if "<script" not in html.lower():
        return True
    shown = f"{text}\n{link_labels}".casefold()
    topic = [word for word in re.findall(r"[^\W_]{4,}", _ASKING.sub(" ", request_topic(request)).casefold())]
    # Drop the ending, so "warranties" also finds "warranty".
    return not topic or any(word[: max(4, len(word) - 3)] in shown for word in topic)


def chromium_missing(exc: BaseException) -> bool:
    return "executable doesn't exist" in str(exc).lower()


async def fetch_without_browser(
    url: str, *, tool: str, scope: BrowserHostScope, max_chars: int = _MAX_HTML_CHARS,
) -> tuple[str, str] | None:
    """The page's address and markup, or None with the reason in ``scope.open_failure``.

    The ordinary reader refuses private addresses and checks every redirect. It can't fill in or click anything.
    """
    from hearth_nb.web_search_runtime import fetch_https_page_result

    if scope.edits_requested or not scope.allow_top_level_request(url):
        scope.open_failure = PAGE_NO_BROWSER
        return None
    log_browser_request_host(tool, host_from_https_url(url) or "")
    result = await fetch_https_page_result(url, max_bytes=max_chars)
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

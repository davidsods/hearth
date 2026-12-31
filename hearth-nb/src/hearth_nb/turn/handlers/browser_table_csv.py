"""Display one web table without passing its cells through the agent loop."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from hearth_nb.browser.backend import (
    BrowserPageState,
    PlaywrightBrowserBackend,
    ensure_browser_page,
    get_browser_backend,
)
from hearth_nb.browser.flags import browser_disabled_message, nb_browser_enabled
from hearth_nb.browser.handoff import navigation_barrier
from hearth_nb.browser.runtime import (
    browser_host_scope,
    browser_session,
    set_browser_session,
    signed_in_profile_turn_refusal,
)
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.flags import nb_browser_signed_in_profile_enabled
from hearth_nb.turn.protocol import HandlerResult

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext

_REQUEST = re.compile(
    r"(?:please )?(?:use (?:the|your) browser to )?(?:show(?: me)?|display) "
    r"(?:the|one|a single) (?:web )?table (?:at|on|from) (?P<url>https?://[^\s<>]+) as CSV[.!?]?",
    re.IGNORECASE,
)
_NOT_OPEN = "I couldn't open that page for CSV export."


class _CsvReply(str):
    """Preserve the exact CSV when the chat pipeline adds offers to plain strings."""


class BrowserTableCsvHandler:
    name = "browser_table_csv"

    def match(self, ctx: TurnContext) -> bool:
        return _REQUEST.fullmatch(ctx.user_text.strip()) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult:
        request = _REQUEST.fullmatch(ctx.user_text.strip())
        assert request is not None
        reply = await self._display_csv(request["url"])
        # A future turn must never replay this reply as model context.
        return HandlerResult(reply=reply, remember_history=False)

    async def _display_csv(self, url: str) -> str:
        if not nb_browser_enabled():
            return browser_disabled_message()
        if os.environ.get("HEARTH_NB_BROWSER_TABLE_CSV_ENABLED") != "1":
            return "Browser table CSV export is disabled."
        scope = browser_host_scope()
        if refusal := signed_in_profile_turn_refusal():
            return refusal
        if nb_browser_signed_in_profile_enabled():
            return "Browser table CSV export is unavailable in the signed-in browser."
        if scope is None or scope.handoff or not scope.may_open_url(url)[0]:
            return _NOT_OPEN
        browser = browser_session()
        if browser is None:
            browser = await get_browser_backend()
            set_browser_session(browser)
        if not isinstance(browser, PlaywrightBrowserBackend) or browser.signed_in_profile or browser.manual_control:
            return _NOT_OPEN
        if scope.actions_enabled:
            labels = " ".join(label for href, label in (browser.page.links or ()) if href == url) if browser.page else ""
            if navigation_barrier(
                url, labels, signed_in_profile=scope.is_site_link(url) or scope.is_named_link(url), reading=scope.reading,
            ):
                return _NOT_OPEN
        with user_egress_tool("browser_open", declared_hosts=tuple(sorted(scope.allowed_hosts()))):
            page, _ = await ensure_browser_page(browser, tool="browser_open", scope=scope, url=url)
        if not isinstance(page, BrowserPageState) or scope.handoff:
            return _NOT_OPEN

        export = await browser.extract_table_csv()
        if export is None:
            return "I couldn't read one supported visible table on that page."
        return _CsvReply(export.csv_bytes.decode("utf-8"))

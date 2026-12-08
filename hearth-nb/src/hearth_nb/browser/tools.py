"""Read-only browser tools (HEA-227 slice 1)."""

from __future__ import annotations

import re
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.browser.backend import (
    ensure_browser_page,
    extract_links,
    get_browser_backend,
    visible_text_from_html,
)
from hearth_nb.browser.content import wrap_browser_page_for_tool
from hearth_nb.browser.flags import browser_disabled_message, nb_browser_enabled
from hearth_nb.browser.runtime import (
    browser_host_scope,
    browser_session,
    set_browser_session,
)
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

_BROWSER_TOOL_NAMES = frozenset({
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
})


async def _session_for_turn() -> tuple[object | None, str | None]:
    scope = browser_host_scope()
    if scope is None:
        return None, "TOOL_ERROR: browser turn was not initialized"
    session = browser_session()
    if session is None:
        backend = await get_browser_backend()
        set_browser_session(backend)
        session = backend
    return session, None


def _declared_hosts() -> tuple[str, ...]:
    scope = browser_host_scope()
    if scope is None:
        return ()
    return tuple(sorted(scope.allowed_hosts()))


class BrowserOpenTool(Tool):
    @property
    def name(self) -> str:
        return "browser_open"

    @property
    def description(self) -> str:
        return "Open a web page in the Hearth read-only browser (GET only)."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}

    async def execute(self, url: str) -> ToolResult:
        if not nb_browser_enabled():
            return ToolResult(browser_disabled_message())
        session, err = await _session_for_turn()
        if err:
            return ToolResult(err)
        scope = browser_host_scope()
        assert scope is not None
        with user_egress_tool(self.name, declared_hosts=_declared_hosts()):
            state = await ensure_browser_page(session, tool=self.name, scope=scope, url=url)
        if isinstance(state, str):
            if state.strip().lower().startswith("tool_error"):
                return ToolResult(page_fetch_failed_tool_message(url))
            return ToolResult(state)
        body = wrap_browser_page_for_tool(state.url, state.text)
        safe_url = sanitize_document_text(state.url) or "[page]"
        return ToolResult(f"Opened {safe_url}\n\n{body}")


class BrowserReadTool(Tool):
    @property
    def name(self) -> str:
        return "browser_read"

    @property
    def description(self) -> str:
        return "Read visible text from the current browser page (length-capped)."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self) -> ToolResult:
        if not nb_browser_enabled():
            return ToolResult(browser_disabled_message())
        session, err = await _session_for_turn()
        if err:
            return ToolResult(err)
        scope = browser_host_scope()
        assert scope is not None
        page = getattr(session, "page", None)
        url = page.url if page is not None else ""
        with user_egress_tool(self.name, declared_hosts=_declared_hosts()):
            state = await ensure_browser_page(session, tool=self.name, scope=scope, url=url or None)
        if isinstance(state, str):
            return ToolResult(state)
        body = wrap_browser_page_for_tool(state.url, state.text)
        return ToolResult(body)


class BrowserExtractTool(Tool):
    @property
    def name(self) -> str:
        return "browser_extract"

    @property
    def description(self) -> str:
        return "Extract text from the current page using a CSS selector or substring query."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Substring to find in visible text"},
                "selector": {"type": "string", "description": "Simple CSS selector (#id, .class, tag)"},
            },
        }

    async def execute(self, query: str = "", selector: str = "") -> ToolResult:
        if not nb_browser_enabled():
            return ToolResult(browser_disabled_message())
        session, err = await _session_for_turn()
        if err:
            return ToolResult(err)
        scope = browser_host_scope()
        assert scope is not None
        page = getattr(session, "page", None)
        url = page.url if page is not None else ""
        with user_egress_tool(self.name, declared_hosts=_declared_hosts()):
            state = await ensure_browser_page(session, tool=self.name, scope=scope, url=url or None)
        if isinstance(state, str):
            return ToolResult(state)
        fragment = _extract_fragment(state.html, state.text, query=query, selector=selector)
        if not fragment:
            return ToolResult("TOOL_ERROR: browser_extract found no matching text.")
        body = wrap_browser_page_for_tool(state.url, fragment)
        return ToolResult(body)


class BrowserFindLinksTool(Tool):
    @property
    def name(self) -> str:
        return "browser_find_links"

    @property
    def description(self) -> str:
        return "List http(s) links on the current browser page (href and label, capped)."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self) -> ToolResult:
        if not nb_browser_enabled():
            return ToolResult(browser_disabled_message())
        session, err = await _session_for_turn()
        if err:
            return ToolResult(err)
        scope = browser_host_scope()
        assert scope is not None
        page = getattr(session, "page", None)
        url = page.url if page is not None else ""
        with user_egress_tool(self.name, declared_hosts=_declared_hosts()):
            state = await ensure_browser_page(session, tool=self.name, scope=scope, url=url or None)
        if isinstance(state, str):
            return ToolResult(state)
        links = extract_links(state.url, state.html)[:40]
        if not links:
            return ToolResult("No links found on the page.")
        lines: list[str] = []
        for href, label in links:
            safe_label = sanitize_document_text(label or "") or "(link)"
            safe_href = sanitize_document_text(href or "") or "[link]"
            lines.append(f"- {safe_label}: {safe_href}")
        body = wrap_browser_page_for_tool(state.url, "\n".join(lines))
        return ToolResult(body)


def _extract_fragment(html: str, text: str, *, query: str, selector: str) -> str:
    q = (query or "").strip()
    sel = (selector or "").strip()
    if sel:
        if sel.startswith("#"):
            pattern = re.compile(
                rf'(?is)<[^>]+id=["\']{re.escape(sel[1:])}["\'][^>]*>(.*?)</[^>]+>'
            )
            match = pattern.search(html or "")
            if match:
                return visible_text_from_html(match.group(1))
        elif sel.startswith("."):
            pattern = re.compile(
                rf'(?is)<[^>]+class=["\'][^"\']*{re.escape(sel[1:])}[^"\']*["\'][^>]*>(.*?)</[^>]+>'
            )
            match = pattern.search(html or "")
            if match:
                return visible_text_from_html(match.group(1))
        else:
            pattern = re.compile(
                rf"(?is)<{re.escape(sel)}[^>]*>(.*?)</{re.escape(sel)}>"
            )
            match = pattern.search(html or "")
            if match:
                return visible_text_from_html(match.group(1))
    if q:
        low = (text or "").lower()
        needle = q.lower()
        idx = low.find(needle)
        if idx >= 0:
            start = max(0, idx - 80)
            end = min(len(text), idx + len(q) + 120)
            return text[start:end].strip()
    if not q and not sel:
        return (text or "").strip()
    return ""


def browser_tools() -> list[Tool]:
    return [
        BrowserOpenTool(),
        BrowserReadTool(),
        BrowserExtractTool(),
        BrowserFindLinksTool(),
    ]


__all__ = ["_BROWSER_TOOL_NAMES", "browser_tools"]
"""Read-only browser tools (HEA-227 slice 1)."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.browser.backend import (
    BrowserPageState,
    ensure_browser_page,
    get_browser_backend,
    visible_text_from_html,
)
from hearth_nb.browser.content import wrap_browser_page_for_tool
from hearth_nb.browser.evidence import BrowserToolName, PageObservation
from hearth_nb.browser.flags import browser_disabled_message, nb_browser_enabled
from hearth_nb.browser.runtime import (
    browser_host_scope,
    browser_session,
    set_browser_session,
)
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.web_content_sanitize import PAGE_FILTERED_TOOL_ERROR
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

_BROWSER_TOOL_NAMES = frozenset({
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
})

# Keep page text within AgentRunner's inline result limit so the tool can count it.
_MODEL_RESULT_LIMIT = 4_000


def _list_page_links(
    state: BrowserPageState, scope: BrowserHostScope, *, text: str = ""
) -> tuple[str | None, int]:
    if not state.links:
        return None, 0
    prefix = f"{text}\n\nLinks:\n" if text else ""
    remaining = _MODEL_RESULT_LIMIT - len(wrap_browser_page_for_tool(state.url, "-")) + 1
    remaining -= len(prefix)
    max_notice = f"({len(state.links)} more links omitted)"
    if remaining < len(max_notice):
        return (None if text else max_notice), 0
    remaining -= len(max_notice) + 1
    lines: list[str] = []
    shown: list[str] = []
    for href, label in state.links:
        safe_label = " ".join(sanitize_document_text(label).split()) or "(link)"
        line = f"- {safe_label}: {href}"
        if len(line) + 1 > remaining or sanitize_document_text(line) != line:
            continue
        remaining -= len(line) + 1
        lines.append(line)
        shown.append(href)
    if omitted := len(state.links) - len(shown):
        lines.append(f"({omitted} more links omitted)")
    body = wrap_browser_page_for_tool(state.url, prefix + "\n".join(lines))
    if shown:
        scope.note_link_listing(state.url, shown, body)
    return body, len(shown)


async def _execute_page_tool(
    tool: BrowserToolName, *, url: str | None = None, query: str = "", selector: str = ""
) -> ToolResult:
    scope = browser_host_scope()
    observation = PageObservation(tool, url or "", None, "failed")
    try:
        if not nb_browser_enabled():
            return ToolResult(browser_disabled_message())
        if scope is None:
            return ToolResult("TOOL_ERROR: browser turn was not initialized")
        session = browser_session()
        if session is None:
            session = await get_browser_backend()
            set_browser_session(session)
        with user_egress_tool(tool, declared_hosts=tuple(sorted(scope.allowed_hosts()))):
            state, acquired = await ensure_browser_page(session, tool=tool, scope=scope, url=url)
        observation = acquired
        if isinstance(state, str):
            if tool == "browser_open" and state.strip().lower().startswith("tool_error"):
                return ToolResult(page_fetch_failed_tool_message(url or ""))
            return ToolResult(state)

        if tool == "browser_find_links":
            if state.links is None:
                return ToolResult("Links unavailable on this page")
            body, link_count = _list_page_links(state, scope)
            observation = replace(observation, link_count=link_count)
            return ToolResult(body or "No links found on the page.")

        raw_text = state.text
        if tool == "browser_extract":
            raw_text = _extract_fragment(state.html, raw_text, query=query, selector=selector)
            if not raw_text:
                observation = replace(observation, outcome="failed")
                return ToolResult("TOOL_ERROR: browser_extract found no matching text.")
        prefix = ""
        if tool == "browser_open":
            prefix = f"Opened {sanitize_document_text(state.url) or '[page]'}\n\n"
        visible = sanitize_document_text(raw_text)
        text_chars = len(visible)
        room = _MODEL_RESULT_LIMIT - len(prefix) - len(wrap_browser_page_for_tool(state.url, "-")) + 1
        suffix = ""
        body, link_count = None, 0
        if visible and len(visible) > room:
            if tool == "browser_read" and state.links:
                suffix = f"\n\n({len(state.links)} more links omitted)"
                room -= len(suffix)
            gap = "\n… [truncated]\n"
            if room <= len(gap):
                observation = replace(observation, outcome="not_shown")
                return ToolResult("TOOL_ERROR: The browser page result did not fit.")
            # Preserve the tail, as the runner does for an offloaded result.
            tail = max(1, (room - len(gap)) // 4)
            head = room - len(gap) - tail
            parts = (sanitize_document_text(visible[:head]), sanitize_document_text(visible[-tail:]))
            visible = gap.join(part for part in parts if part)
            text_chars = sum(map(len, parts))
        elif tool == "browser_read":
            body, link_count = _list_page_links(state, scope, text=visible)
        if body is None:
            body = PAGE_FILTERED_TOOL_ERROR if not visible and raw_text.strip() else wrap_browser_page_for_tool(state.url, visible)
        observation = replace(
            observation,
            outcome="text" if visible else ("filtered" if raw_text.strip() else "no_text"),
            text_chars=text_chars,
            link_count=link_count,
        )
        return ToolResult(prefix + body + suffix)
    except BaseException:
        observation = replace(observation, outcome="failed", text_chars=0, link_count=0)
        raise
    finally:
        if scope is not None:
            scope.page_observations.append(observation)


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
        return await _execute_page_tool("browser_open", url=url)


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
        return await _execute_page_tool("browser_read")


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
        return await _execute_page_tool("browser_extract", query=query, selector=selector)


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
        return await _execute_page_tool("browser_find_links")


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

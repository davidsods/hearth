"""Web tools with egress markers (search_web, research_web_page; HEA-158/161)."""

from __future__ import annotations

from typing import Any

from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.fetch_relevance import prepare_fetched_page_tool_payload
from hearth_nb.web_search_runtime import RESEARCH_FETCH_FAILED_MESSAGE
from hearth_nb.web_search_runtime import fetch_https_page_result
from hearth_nb.web_search_runtime import search_web
from nanobot.agent.tools.base import Tool, ToolResult


class SearchWebTool(Tool):
    @property
    def name(self) -> str:
        return "search_web"

    @property
    def description(self) -> str:
        return "Search the public web"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}

    async def execute(self, query: str) -> ToolResult:
        from hearth_nb.prompts.loader import web_research_enabled_from_env

        if not web_research_enabled_from_env():
            return ToolResult("Web research is disabled (HEARTH_WEB_RESEARCH_ENABLED=false).")
        body = ""
        # Close user_egress_tool (declared host scope) before return, including after exceptions.
        with user_egress_tool("search_web", declared_hosts=SEARCH_WEB_BACKEND_HOSTS):
            try:
                from hearth_nb.web_content_sanitize import sanitize_search_web_tool_body

                body = sanitize_search_web_tool_body(await search_web(query))
            except Exception as exc:  # noqa: BLE001 — user-facing tool error
                body = f"TOOL_ERROR: search_web failed ({type(exc).__name__})"
        return ToolResult(body)


class ResearchWebPageTool(Tool):
    @property
    def name(self) -> str:
        return "research_web_page"

    @property
    def description(self) -> str:
        return "Fetch a public https page"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}

    async def execute(self, url: str) -> ToolResult:
        from hearth_nb.prompts.loader import web_research_enabled_from_env

        if not web_research_enabled_from_env():
            return ToolResult("Web research is disabled (HEARTH_WEB_RESEARCH_ENABLED=false).")
        host = host_from_https_url(url)
        if not host:
            return ToolResult("TOOL_ERROR: research_web_page requires an https URL")
        body = ""
        with user_egress_tool("research_web_page", declared_hosts=(host,)):
            try:
                fetched = await fetch_https_page_result(url)
                if not fetched.ok:
                    body = RESEARCH_FETCH_FAILED_MESSAGE
                else:
                    body = prepare_fetched_page_tool_payload(url, fetched.text)
            except Exception:  # noqa: BLE001 — user-facing tool error
                body = RESEARCH_FETCH_FAILED_MESSAGE
        return ToolResult(body)
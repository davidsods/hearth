"""Web tools with egress markers (search_web, research_web_page; HEA-158)."""

from __future__ import annotations

from typing import Any

from hearth_nb.egress_policy import user_egress_tool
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
        with user_egress_tool("search_web"):
            return ToolResult(f"search_web not implemented query={query!r}")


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
        with user_egress_tool("research_web_page"):
            return ToolResult(f"research_web_page not implemented url={url!r}")
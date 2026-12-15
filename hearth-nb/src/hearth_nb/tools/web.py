"""Web tools with egress markers (search_web, research_web_page; HEA-158/161)."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

from hearth_nb.context_budget import FETCH_TRUNCATION_NOTE
from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.egress_proxy_resolve import ip_literal_forbidden
from hearth_nb.fetch_relevance import prepare_fetched_page_tool_payload
from hearth_nb.flags import flag_env_value
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message
from hearth_nb.web_search_runtime import fetch_https_page_result
from hearth_nb.web_search_runtime import search_web
from nanobot.agent.tools.base import Tool, ToolResult


# Match the agent loop's inline result limit so it keeps the header and both fences.
_SEARCH_RESULT_CHAR_LIMIT = 4000
_SEARCH_URL_LIST_CHAR_LIMIT = 1000


def _search_read_host_allowed(host: str) -> bool:
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".localdomain")):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # The direct transport's resolver accepts legacy IPv4 spellings.
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return True
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return not ip_literal_forbidden(address)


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
        # Close user_egress_tool (declared host scope) before return, including after exceptions.
        with user_egress_tool("search_web", declared_hosts=SEARCH_WEB_BACKEND_HOSTS):
            try:
                from hearth_nb.web_content_sanitize import sanitize_search_web_tool_body

                body = sanitize_search_web_tool_body(await search_web(query))
            except Exception as exc:  # noqa: BLE001 — user-facing tool error
                return ToolResult(f"TOOL_ERROR: search_web failed ({type(exc).__name__})")

            if (
                not flag_env_value("HEARTH_NB_SEARCH_READS_PAGE_ENABLED")
                or not body.startswith("Search results:\n")
                or "\ncontent from " in body.lower()
            ):
                return ToolResult(body)

            url_list = body
            if len(url_list) > _SEARCH_URL_LIST_CHAR_LIMIT:
                url_list = url_list[:_SEARCH_URL_LIST_CHAR_LIMIT].rpartition("\n")[0]

            attempts = 0
            for url in body.splitlines()[1:]:
                if attempts == 2:
                    break
                if (
                    len(url) > _SEARCH_URL_LIST_CHAR_LIMIT
                    or not url.lower().startswith("https://")
                    or any(char.isspace() for char in url)
                ):
                    continue
                try:
                    host = host_from_https_url(url)
                    if not host or not _search_read_host_allowed(host):
                        continue
                    attempts += 1
                    # Match ResearchWebPageTool's scope and redirect handling.
                    # The shared direct fetch can follow redirects to private hosts.
                    with user_egress_tool("research_web_page", declared_hosts=(host,)):
                        fetched = await fetch_https_page_result(url)
                    if not fetched.ok:
                        continue
                    page = prepare_fetched_page_tool_payload(url, fetched.text)
                    if not page.startswith(f"Content from {url}:\n"):
                        continue

                    remaining = _SEARCH_RESULT_CHAR_LIMIT - len(url_list) - 2
                    if len(page) > remaining:
                        header, sep, fenced = page.partition("\n\n")
                        start, _, text_and_end = fenced.partition("\n")
                        excerpt, _, end = text_and_end.rpartition("\n")
                        prefix = f"{header}{sep}{start}\n"
                        suffix = f"{FETCH_TRUNCATION_NOTE}\n{end}"
                        room = remaining - len(prefix) - len(suffix)
                        if room <= 0:
                            continue
                        page = prefix + excerpt[:room].rstrip() + suffix
                    return ToolResult(f"{url_list}\n\n{page}")
                except Exception:  # noqa: BLE001 — optional read, keep the search results
                    continue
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
            return ToolResult(page_fetch_failed_tool_message(url))
        body = ""
        with user_egress_tool("research_web_page", declared_hosts=(host,)):
            try:
                fetched = await fetch_https_page_result(url)
                if not fetched.ok:
                    body = page_fetch_failed_tool_message(url)
                else:
                    body = prepare_fetched_page_tool_payload(url, fetched.text)
            except Exception:  # noqa: BLE001 — user-facing tool error
                body = page_fetch_failed_tool_message(url)
        return ToolResult(body)

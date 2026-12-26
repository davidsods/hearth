"""Web tools with egress markers (search_web, research_web_page; HEA-158/161)."""

from __future__ import annotations

from typing import Any

from hearth_nb.context_budget import FETCH_TRUNCATION_NOTE
from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.fetch_relevance import (
    FetchedPageToolResult,
    prepare_fetched_page_tool_payload,
    turn_user_query_for_fetch,
)
from hearth_nb.flags import flag_env_value
from hearth_nb.web_grounding import (
    NOT_GROUNDED_TOOL_RESULT,
    inline_pages_answer_query,
    page_answers_query,
)
from hearth_nb.web_search_runtime import (
    fetch_https_page_result,
    page_fetch_failed_tool_message,
    public_page_host_allowed,
    run_with_web_egress,
    search_web,
)
from nanobot.agent.tools.base import Tool, ToolResult


# Match the agent loop's inline result limit so it keeps the header and both fences.
_SEARCH_RESULT_CHAR_LIMIT = 4000
_SEARCH_URL_LIST_CHAR_LIMIT = 1000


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

        async def run_search() -> ToolResult:
            try:
                from hearth_nb.web_content_sanitize import sanitize_search_web_tool_body

                body = sanitize_search_web_tool_body(await search_web(query))
            except Exception as exc:  # noqa: BLE001 — user-facing tool error
                return ToolResult(f"TOOL_ERROR: search_web failed ({type(exc).__name__})")

            if not body.startswith("Search results:\n"):
                return ToolResult(body)
            # HEA-454: a backend that already returns page text is judged the same way.
            if "\nContent from " in body:
                if inline_pages_answer_query(
                    body, user_query=turn_user_query_for_fetch(), search_query=query,
                ):
                    return ToolResult(body)
                return ToolResult(NOT_GROUNDED_TOOL_RESULT)
            if not flag_env_value("HEARTH_NB_SEARCH_READS_PAGE_ENABLED"):
                return ToolResult(body)

            url_list = body
            if len(url_list) > _SEARCH_URL_LIST_CHAR_LIMIT:
                url_list = url_list[:_SEARCH_URL_LIST_CHAR_LIMIT].rpartition("\n")[0]

            attempts = 0
            off_topic = False
            for url in body.splitlines()[1:]:
                if attempts == 2:
                    break
                if (
                    len(url) > _SEARCH_RESULT_CHAR_LIMIT
                    or not url.lower().startswith("https://")
                    or any(char.isspace() for char in url)
                ):
                    continue
                try:
                    host = host_from_https_url(url)
                    if not host or not public_page_host_allowed(host):
                        continue
                    attempts += 1
                    fetched = await run_with_web_egress(
                        "research_web_page", (host,), lambda: fetch_https_page_result(url)
                    )
                    if not fetched.ok:
                        continue
                    prepared = prepare_fetched_page_tool_payload(url, fetched.text, fetch_truncated=fetched.truncated)
                    page = str(prepared)
                    if not page.startswith(f"Content from {url}:\n"):
                        continue
                    if not page_answers_query(
                        url, page, user_query=turn_user_query_for_fetch(), search_query=query,
                    ):
                        off_topic = True
                        continue

                    remaining = _SEARCH_RESULT_CHAR_LIMIT - len(url_list) - 2
                    truncated = prepared.truncated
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
                        truncated = True
                    return FetchedPageToolResult(f"{url_list}\n\n{page}", truncated=truncated)
                except Exception:  # noqa: BLE001 — optional read, keep the search results
                    continue
            # HEA-454: every page read was about something else; offer no URLs to cite.
            return ToolResult(NOT_GROUNDED_TOOL_RESULT if off_topic else body)

        return await run_with_web_egress("search_web", SEARCH_WEB_BACKEND_HOSTS, run_search)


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
        try:
            fetched = await run_with_web_egress(
                "research_web_page", (host,), lambda: fetch_https_page_result(url)
            )
            if fetched.ok:
                return prepare_fetched_page_tool_payload(url, fetched.text, fetch_truncated=fetched.truncated)
        except Exception:  # noqa: BLE001 — user-facing tool error
            pass
        return ToolResult(page_fetch_failed_tool_message(url))

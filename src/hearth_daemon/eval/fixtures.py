"""Thread fixtures for eval (simulates poisoned production history)."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

POISONED_THREAD_FIXTURE: list[tuple[str, str]] = [
    ("user", "Reply with exactly: hearth-e2e-ok3"),
    (
        "assistant",
        "It seems that the research_web_page tool can only be used for explicit web "
        "lookup requests. In this case, I can assist you with clarifying the user's "
        "question or ask them to provide more information.",
    ),
    ("user", "Reply with exactly: hearth-e2e-ok4"),
    (
        "assistant",
        "TOOL_ERROR: research_web_page is only for explicit web lookup requests.",
    ),
]


@contextlib.contextmanager
def offline_web() -> Iterator[None]:
    """Fail web search/fetch immediately (HEA-204).

    Turns search and prefetch in code, before the model runs, so TestModel alone does
    not keep ``--mock`` offline. Per-case fixtures in the runner still layer on top.
    """
    import hearth_daemon.tools.web_research as web_research
    import hearth_daemon.tools.web_search as web_search

    async def _blocked(*_args: Any, **_kwargs: Any) -> Any:
        raise web_research.WebResearchError("Web access is disabled in mock evals.")

    search, fetch = web_search.search_web_urls, web_research.fetch_page_text
    web_search.search_web_urls = _blocked  # type: ignore[assignment]
    web_research.fetch_page_text = _blocked  # type: ignore[assignment]
    try:
        yield
    finally:
        web_search.search_web_urls = search  # type: ignore[assignment]
        web_research.fetch_page_text = fetch  # type: ignore[assignment]

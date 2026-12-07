"""Regression coverage for HEA-209 search query expansion."""

from __future__ import annotations

import asyncio

from hearth_nb.query_expansion import expand_search_query
from hearth_nb import web_search_runtime as runtime


def test_expands_common_place_abbreviations() -> None:
    assert expand_search_query("weather in SF tomorrow") == "weather in San Francisco tomorrow"


def test_preserves_non_matching_and_protected_text() -> None:
    query = (
        'sf https://example.test/SF?place=NYC www.example.test/SF email-SF@example.test '
        '"SF" \'NYC\' SFO ASF'
    )
    assert expand_search_query(query) == query


def test_search_backend_receives_expanded_query() -> None:
    received: list[tuple[str, int]] = []

    async def backend(query: str, *, max_results: int) -> str:
        received.append((query, max_results))
        return "mocked results"

    runtime.install_eval_web_transport(search=backend)
    try:
        assert asyncio.run(runtime.search_web("weather in SF tomorrow")) == "mocked results"
    finally:
        runtime.clear_eval_web_transport()

    assert received == [("weather in San Francisco tomorrow", 5)]

"""Hermetic regression coverage for HEA-207's fixed no-account search loop."""

from __future__ import annotations

import asyncio

import httpx

from hearth_nb import web_search_runtime as runtime


class _DDGS:
    calls: list[str] = []
    outcomes: dict[str, object] = {}
    closed: list[str] = []

    def __init__(self, *, timeout: int) -> None:
        assert timeout == 5
        self.backend = ""

    def __enter__(self) -> _DDGS:
        return self

    def __exit__(self, *_: object) -> None:
        self.closed.append(self.backend)

    def text(self, query: str, *, max_results: int, backend: str) -> object:
        assert query and max_results
        self.backend = backend
        self.calls.append(backend)
        outcome = self.outcomes.get(backend, [])
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _reset(monkeypatch) -> None:
    _DDGS.calls = []
    _DDGS.closed = []
    _DDGS.outcomes = {}
    runtime._BACKEND_COOLDOWNS.clear()
    runtime._SESSION_BLOCKED_BACKENDS.clear()
    monkeypatch.setattr("ddgs.DDGS", _DDGS)
    monkeypatch.setattr(
        runtime.subprocess,
        "run",
        lambda *args, **kwargs: type("Result", (), {"returncode": 1, "stdout": ""})(),
    )


def test_429_rotates_to_second_backend_and_closes_every_client(monkeypatch) -> None:
    _reset(monkeypatch)
    backoffs: list[float] = []
    monkeypatch.setattr(runtime, "_sleep", backoffs.append)
    _DDGS.outcomes = {"yahoo": RuntimeError("HTTP 429"), "startpage": [{"href": "https://ok.test"}]}
    assert runtime.search_web_sync("hello") == "Search results:\nhttps://ok.test"
    assert _DDGS.calls == ["yahoo", "startpage"]
    assert _DDGS.closed == ["yahoo", "startpage"]
    assert "yahoo" in runtime._BACKEND_COOLDOWNS
    assert backoffs == [0.5]


def test_403_blocks_backend_for_session(monkeypatch) -> None:
    _reset(monkeypatch)
    _DDGS.outcomes = {"yahoo": RuntimeError("HTTP 403"), "startpage": [{"href": "https://ok.test"}]}
    runtime.search_web_sync("first")
    runtime.search_web_sync("second")
    assert _DDGS.calls == ["yahoo", "startpage", "startpage"]


def test_only_fixed_enabled_backends_are_requested(monkeypatch) -> None:
    _reset(monkeypatch)
    _DDGS.outcomes = {"yahoo": [{"href": "https://ok.test"}]}
    runtime.search_web_sync("hello")
    assert _DDGS.calls == ["yahoo"]
    assert "auto" not in _DDGS.calls


def test_empty_query_is_unchanged(monkeypatch) -> None:
    _reset(monkeypatch)
    assert runtime.search_web_sync(" ") == "TOOL_ERROR: empty search query"
    assert not _DDGS.calls


def test_tavily_is_skipped_without_key_and_used_with_env_key(monkeypatch) -> None:
    _reset(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(runtime.httpx, "post", lambda *args, **kwargs: calls.append("post"))
    tavily_key = runtime._tavily_key
    monkeypatch.delenv("HEARTH_TAVILY_API_KEY", raising=False)
    monkeypatch.setattr(runtime, "_tavily_key", lambda: None)
    assert runtime.search_web_sync("hello").startswith("TOOL_ERROR:")
    assert not calls

    def post(url: str, *, json: dict[str, object], timeout: float) -> httpx.Response:
        assert url == "https://api.tavily.com/search" and json["api_key"] == "test-key" and timeout == 5.0
        return httpx.Response(200, request=httpx.Request("POST", url), json={"results": [{"url": "https://tavily.test"}]})

    monkeypatch.setenv("HEARTH_TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(runtime, "_tavily_key", tavily_key)
    monkeypatch.setattr(runtime.httpx, "post", post)
    assert runtime.search_web_sync("hello") == "Search results:\nhttps://tavily.test"


def test_eval_hook_and_flag_off_behavior_are_unchanged(monkeypatch) -> None:
    _reset(monkeypatch)
    from hearth_nb.tools.web import SearchWebTool

    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "false")
    assert "disabled" in str(asyncio.run(SearchWebTool().execute("hello")))

    async def hook(query: str, *, max_results: int) -> str:
        assert query == "hello" and max_results == 5
        return "eval result"

    runtime.install_eval_web_transport(search=hook)
    try:
        assert asyncio.run(runtime.search_web("hello")) == "eval result"
    finally:
        runtime.clear_eval_web_transport()


def test_new_egress_hosts_are_declared() -> None:
    from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS

    assert {"search.yahoo.com", "www.startpage.com", "www.mojeek.com", "api.tavily.com"} <= SEARCH_WEB_BACKEND_HOSTS

"""Hermetic regression coverage for HEA-207 search backend chain."""

from __future__ import annotations

import asyncio

import httpx

from hearth_nb import web_search_runtime as runtime


class _DDGS:
    calls: list[str] = []
    outcomes: dict[str, object] = {}
    closed: list[str] = []

    def __init__(self, *, timeout: int, proxy: str | None = None) -> None:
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
    monkeypatch.setattr(runtime, "_uniform", lambda _a, _b: 1.0)
    monkeypatch.delenv("HEARTH_NB_TAVILY_ENABLED", raising=False)


def test_429_retries_with_backoff_then_rotates_backend(monkeypatch) -> None:
    _reset(monkeypatch)
    backoffs: list[float] = []
    monkeypatch.setattr(runtime, "_sleep", backoffs.append)
    _DDGS.outcomes = {
        "duckduckgo": RuntimeError("HTTP 429"),
        "yahoo": [{"href": "https://ok.test"}],
    }
    assert runtime.search_web_sync("hello") == "Search results:\nhttps://ok.test"
    assert _DDGS.calls == ["duckduckgo", "duckduckgo", "yahoo"]
    assert "duckduckgo" in runtime._BACKEND_COOLDOWNS
    assert len(backoffs) == 1
    assert backoffs[0] == runtime._INITIAL_BACKOFF_SECONDS * 1.0


def test_empty_results_rotate_without_stopping(monkeypatch) -> None:
    _reset(monkeypatch)
    _DDGS.outcomes = {
        "duckduckgo": [],
        "yahoo": [],
        "brave": [{"href": "https://ok.test"}],
    }
    body = runtime.search_web_sync("hello")
    assert body == "Search results:\nhttps://ok.test"
    assert _DDGS.calls == ["duckduckgo", "yahoo", "brave"]


def test_all_backends_fail_user_message_has_no_traceback(monkeypatch) -> None:
    _reset(monkeypatch)
    _DDGS.outcomes = {name: [] for name in runtime._SEARCH_BACKENDS}
    body = runtime.search_web_sync("hello")
    assert body == runtime.SEARCH_ALL_BACKENDS_FAILED_MESSAGE
    assert "Traceback" not in body
    assert "DDGSException" not in body
    assert _DDGS.calls == list(runtime._SEARCH_BACKENDS)


def test_403_blocks_backend_for_session(monkeypatch) -> None:
    _reset(monkeypatch)
    _DDGS.outcomes = {
        "duckduckgo": RuntimeError("HTTP 403"),
        "yahoo": [{"href": "https://ok.test"}],
    }
    runtime.search_web_sync("first")
    runtime.search_web_sync("second")
    assert _DDGS.calls == ["duckduckgo", "yahoo", "yahoo"]


def test_only_explicit_backends_are_requested(monkeypatch) -> None:
    _reset(monkeypatch)
    _DDGS.outcomes = {"duckduckgo": [{"href": "https://ok.test"}]}
    runtime.search_web_sync("hello")
    assert _DDGS.calls == ["duckduckgo"]
    assert set(runtime._SEARCH_BACKENDS) == {"duckduckgo", "yahoo", "brave"}
    assert "auto" not in runtime._SEARCH_BACKENDS


def test_empty_query_is_unchanged(monkeypatch) -> None:
    _reset(monkeypatch)
    assert runtime.search_web_sync(" ") == "TOOL_ERROR: empty search query"
    assert not _DDGS.calls


def test_wall_time_cap_stops_before_last_backend(monkeypatch) -> None:
    _reset(monkeypatch)
    clock = {"t": 0.0}

    def monotonic() -> float:
        return clock["t"]

    def sleep(delay: float) -> None:
        clock["t"] += delay

    monkeypatch.setattr(runtime.time, "monotonic", monotonic)
    monkeypatch.setattr(runtime, "_sleep", sleep)
    _DDGS.outcomes = {"duckduckgo": RuntimeError("HTTP 429")}
    body = runtime.search_web_sync("hello")
    assert body == runtime.SEARCH_ALL_BACKENDS_FAILED_MESSAGE
    assert clock["t"] <= runtime._MAX_WALL_SECONDS + 0.01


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


def test_disabled_or_unknown_backend_never_widens_engine_set(monkeypatch) -> None:
    _reset(monkeypatch)
    monkeypatch.setattr(
        runtime,
        "_SEARCH_BACKENDS",
        ("duckduckgo", "bing", "not_a_backend", "brave"),
    )
    _DDGS.outcomes = {
        "duckduckgo": [],
        "brave": [{"href": "https://ok.test"}],
    }
    body = runtime.search_web_sync("hello")
    assert body == "Search results:\nhttps://ok.test"
    assert _DDGS.calls == ["duckduckgo", "brave"]
    assert "bing" not in _DDGS.calls
    assert "not_a_backend" not in _DDGS.calls
    assert "auto" not in _DDGS.calls


def test_each_rotation_backend_maps_to_declared_egress_hosts() -> None:
    from ddgs.engines import ENGINES

    from hearth_nb.egress_hosts import (
        SEARCH_WEB_BACKEND_HOSTS,
        SEARCH_WEB_DDGS_BACKEND_HOSTS,
        SEARCH_WEB_DDGS_BACKENDS,
        TAVILY_SEARCH_HOSTS,
    )

    enabled_text = frozenset(ENGINES.get("text", {}))
    assert runtime._SEARCH_BACKENDS == SEARCH_WEB_DDGS_BACKENDS
    for backend in SEARCH_WEB_DDGS_BACKENDS:
        assert backend in enabled_text, f"ddgs backend {backend!r} is disabled or missing"
        declared = SEARCH_WEB_DDGS_BACKEND_HOSTS.get(backend, frozenset())
        assert declared, f"missing host map for ddgs backend {backend!r}"
        assert declared <= SEARCH_WEB_BACKEND_HOSTS
    assert TAVILY_SEARCH_HOSTS <= SEARCH_WEB_BACKEND_HOSTS

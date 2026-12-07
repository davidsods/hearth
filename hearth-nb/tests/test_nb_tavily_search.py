"""Hermetic tests for optional Tavily search (HEARTH_NB_TAVILY_ENABLED)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from hearth_nb import tracing as nb_tracing
from hearth_nb import web_search_runtime as runtime
from hearth_nb.app import HearthSettings, load_settings
from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.tavily_search import (
    HEARTH_NB_TAVILY_API_KEY_ENV,
    HEARTH_NB_TAVILY_ENABLED_ENV,
    load_tavily_api_key,
    register_tavily_key_redaction,
    reset_tavily_daily_counter_for_tests,
)
from hearth_nb.tools.web import SearchWebTool

FAKE_KEY = "tvly-TESTKEY1234567890"


class _DDGS:
    calls: list[str] = []
    outcomes: dict[str, object] = {}

    def __init__(self, *, timeout: int) -> None:
        self.backend = ""

    def __enter__(self) -> _DDGS:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def text(self, query: str, *, max_results: int, backend: str) -> object:
        self.backend = backend
        self.calls.append(backend)
        outcome = self.outcomes.get(backend, [])
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(autouse=True)
def _fresh_tracing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    nb_tracing._RUNTIMES.clear()
    yield
    for rt in list(nb_tracing._RUNTIMES.values()):
        rt.store.close()
    nb_tracing._RUNTIMES.clear()


def _tracing_settings(tmp_path: Path) -> HearthSettings:
    base = load_settings()
    return HearthSettings(
        ollama_base_url=base.ollama_base_url,
        ollama_model=base.ollama_model,
        ollama_num_ctx=base.ollama_num_ctx,
        ollama_api_key=base.ollama_api_key,
        ollama_keep_alive=base.ollama_keep_alive,
        ollama_preload_on_startup=base.ollama_preload_on_startup,
        ollama_reasoning_effort=base.ollama_reasoning_effort,
        data_dir=tmp_path / "data",
        tracing_enabled=True,
    )


@pytest.fixture
def _ddgs_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    _DDGS.calls = []
    _DDGS.outcomes = {}
    runtime._BACKEND_COOLDOWNS.clear()
    runtime._SESSION_BLOCKED_BACKENDS.clear()
    monkeypatch.setattr("ddgs.DDGS", _DDGS)
    reset_tavily_daily_counter_for_tests()


def test_flag_off_never_calls_tavily(monkeypatch: pytest.MonkeyPatch, _ddgs_reset: None) -> None:
    monkeypatch.delenv(HEARTH_NB_TAVILY_ENABLED_ENV, raising=False)
    tavily_posts: list[str] = []
    monkeypatch.setattr(runtime.httpx, "post", lambda *a, **k: tavily_posts.append("post"))
    _DDGS.outcomes = {"yahoo": [{"href": "https://free.test"}]}
    assert runtime.search_web_sync("hello") == "Search results:\nhttps://free.test"
    assert not tavily_posts


def test_flag_on_without_key_falls_back_and_traces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ddgs_reset: None,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    monkeypatch.delenv(HEARTH_NB_TAVILY_API_KEY_ENV, raising=False)
    monkeypatch.setattr(
        "hearth_nb.tavily_search.subprocess.run",
        lambda *a, **k: type("Result", (), {"returncode": 1, "stdout": ""})(),
    )
    _DDGS.outcomes = {"yahoo": [{"href": "https://free.test"}]}
    rt = nb_tracing.get_tracing(_tracing_settings(tmp_path))
    assert rt is not None
    with rt.turn(source="test", channel="test", chat_id="1", user_message="search") as turn:
        trace_id = turn.trace_id
        body = runtime.search_web_sync("hello")
    trace = rt.store.full_trace(trace_id)
    assert body == "Search results:\nhttps://free.test"
    events = (trace or {}).get("events") or []
    fallbacks = [e for e in events if e.get("name") == "web_search.tavily.fallback"]
    assert fallbacks and "no API key" in str((fallbacks[0].get("attrs") or {}).get("reason", ""))


def test_flag_on_uses_bearer_and_free_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ddgs_reset: None,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    monkeypatch.setenv(HEARTH_NB_TAVILY_API_KEY_ENV, FAKE_KEY)
    seen: dict[str, object] = {}

    def _post(url: str, *, json: dict, headers: dict, timeout: float) -> httpx.Response:
        seen["url"] = url
        seen["auth"] = headers.get("Authorization")
        seen["json"] = json
        raise httpx.ConnectError(f"boom with secret {FAKE_KEY}")

    monkeypatch.setattr("hearth_nb.tavily_search.httpx.post", _post)
    _DDGS.outcomes = {"yahoo": [{"href": "https://fallback.test"}]}
    rt = nb_tracing.get_tracing(_tracing_settings(tmp_path))
    assert rt is not None
    with rt.turn(source="test", channel="test", chat_id="1", user_message="q") as turn:
        trace_id = turn.trace_id
        body = runtime.search_web_sync("hello")
    trace = rt.store.full_trace(trace_id)
    assert body == "Search results:\nhttps://fallback.test"
    assert seen["auth"] == f"Bearer {FAKE_KEY}"
    assert FAKE_KEY not in json.dumps(trace)
    events = [e for e in ((trace or {}).get("events") or []) if e.get("name") == "web_search.tavily.fallback"]
    assert events


def test_fake_key_redacted_in_traces_and_egress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    stop_egress_sampler()
    log_path = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log_path))
    maybe_install_egress_logger()
    register_tavily_key_redaction(FAKE_KEY)
    leaked = f"token {FAKE_KEY} in message"
    assert FAKE_KEY not in redact_secrets(leaked)
    rt = nb_tracing.get_tracing(_tracing_settings(tmp_path))
    assert rt is not None
    with rt.turn(source="test", channel="test", chat_id="1", user_message=leaked) as turn:
        trace_id = turn.trace_id
        turn.final_reply = leaked
        exc_text = redact_secrets(f"{httpx.ConnectError(f'failed auth {FAKE_KEY}')}")
        assert FAKE_KEY not in exc_text
    raw = json.dumps(rt.store.full_trace(trace_id))
    assert FAKE_KEY not in raw
    if log_path.exists():
        assert FAKE_KEY not in log_path.read_text(encoding="utf-8")


def test_daily_cap_triggers_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ddgs_reset: None,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    monkeypatch.setenv(HEARTH_NB_TAVILY_API_KEY_ENV, FAKE_KEY)
    monkeypatch.setenv("HEARTH_NB_TAVILY_DAILY_CAP", "1")
    reset_tavily_daily_counter_for_tests()
    posts: list[str] = []

    def _ok_post(*_a, **_k) -> httpx.Response:
        posts.append("ok")
        url = "https://api.tavily.com/search"
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"results": [{"url": "https://tavily.test"}]},
        )

    monkeypatch.setattr("hearth_nb.tavily_search.httpx.post", _ok_post)
    assert runtime.search_web_sync("one") == "Search results:\nhttps://tavily.test"
    _DDGS.outcomes = {"yahoo": [{"href": "https://free.test"}]}
    body = runtime.search_web_sync("two")
    assert body == "Search results:\nhttps://free.test"
    assert len(posts) == 1


def test_load_key_from_env_for_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_TAVILY_API_KEY_ENV, FAKE_KEY)
    assert load_tavily_api_key() == FAKE_KEY


def test_keychain_subprocess_list_is_literal(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[list[str]] = []

    def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.delenv(HEARTH_NB_TAVILY_API_KEY_ENV, raising=False)
    monkeypatch.setattr("hearth_nb.tavily_search.subprocess.run", _run)
    assert load_tavily_api_key() is None
    assert captured == [["security", "find-generic-password", "-s", "hearth-tavily", "-w"]]


def test_tool_path_flag_off_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "false")
    out = asyncio.run(SearchWebTool().execute("hello"))
    assert "disabled" in str(out)
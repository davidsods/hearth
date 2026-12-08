"""Hermetic tests for optional Tavily search (HEARTH_NB_TAVILY_ENABLED)."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import uuid
from datetime import date
from pathlib import Path

import httpx
import pytest

from hearth_nb import tavily_search
from hearth_nb import tracing as nb_tracing
from hearth_nb import web_search_runtime as runtime
from hearth_nb.app import HearthSettings, load_settings
from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.tavily_search import (
    HEARTH_NB_TAVILY_ENABLED_ENV,
    HEARTH_TAVILY_API_KEY_ENV,
    load_tavily_api_key,
    register_tavily_key_redaction,
    reset_tavily_daily_counter_for_tests,
)
from hearth_nb.tools.web import SearchWebTool

_KEYCHAIN_ARGV = ["security", "find-generic-password", "-s", "hearth-tavily", "-w"]
_ENV_KEY_NAMES = ("TAVILY_API_KEY", "HEARTH_TAVILY_API_KEY", "HEARTH_NB_TAVILY_API_KEY")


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


def _probe() -> str:
    """Runtime stand-in. Not a credential and not stored in the repo."""
    return "probe-" + uuid.uuid4().hex


def _shape_fixture() -> str:
    """Pattern stand-in for redaction. Not a credential."""
    return "tvly-" + ("0" * 12)


def _keychain(monkeypatch: pytest.MonkeyPatch, secret: str | None) -> list[list[str]]:
    captured: list[list[str]] = []

    def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(list(cmd))
        if secret:
            return subprocess.CompletedProcess(cmd, 0, secret + "\n", "")
        return subprocess.CompletedProcess(cmd, 44, "", "")

    monkeypatch.setattr("hearth_nb.tavily_search.subprocess.run", _run)
    return captured


@pytest.fixture(autouse=True)
def _fresh_tracing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv(HEARTH_NB_TAVILY_ENABLED_ENV, raising=False)
    for name in _ENV_KEY_NAMES:
        monkeypatch.delenv(name, raising=False)
    tavily_search._REGISTERED_KEYS.clear()
    nb_tracing._RUNTIMES.clear()
    yield
    for rt in list(nb_tracing._RUNTIMES.values()):
        rt.store.close()
    nb_tracing._RUNTIMES.clear()
    tavily_search._REGISTERED_KEYS.clear()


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
    probe = _probe()
    for name in _ENV_KEY_NAMES:
        monkeypatch.setenv(name, probe)
    captured = _keychain(monkeypatch, probe)
    tavily_posts: list[str] = []
    monkeypatch.setattr(
        "hearth_nb.tavily_search.httpx.post",
        lambda *a, **k: tavily_posts.append("post"),
    )
    _DDGS.outcomes = {"duckduckgo": [{"href": "https://free.test"}]}
    assert runtime.search_web_sync("hello") == "Search results:\nhttps://free.test"
    _DDGS.outcomes = {}
    failed = runtime.search_web_sync("again")
    assert failed.startswith("TOOL_ERROR")
    assert captured == []
    assert not tavily_posts
    assert probe not in failed


def test_flag_on_without_key_falls_back_and_traces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ddgs_reset: None,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    monkeypatch.setattr(
        "hearth_nb.tavily_search.subprocess.run",
        lambda *a, **k: type("Result", (), {"returncode": 1, "stdout": ""})(),
    )
    _DDGS.outcomes = {"duckduckgo": [{"href": "https://free.test"}]}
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
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = _probe()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    _keychain(monkeypatch, probe)
    caplog.set_level(logging.DEBUG)
    seen: dict[str, object] = {}

    def _post(url: str, *, json: dict, headers: dict, timeout: float) -> httpx.Response:
        seen["url"] = url
        seen["auth"] = headers.get("Authorization")
        seen["json"] = json
        raise httpx.ConnectError(f"boom with secret {probe}")

    monkeypatch.setattr("hearth_nb.tavily_search.httpx.post", _post)
    _DDGS.outcomes = {"duckduckgo": [{"href": "https://fallback.test"}]}
    rt = nb_tracing.get_tracing(_tracing_settings(tmp_path))
    assert rt is not None
    with rt.turn(source="test", channel="test", chat_id="1", user_message="q") as turn:
        trace_id = turn.trace_id
        body = runtime.search_web_sync("hello")
    logging.getLogger("hearth.test.tavily").error("transport failed %s", probe)
    try:
        raise RuntimeError(probe)
    except RuntimeError:
        logging.getLogger("hearth.test.tavily").exception("wrapped failure")
    trace = json.dumps(rt.store.full_trace(trace_id))
    log_text = "\n".join(
        record.getMessage() + "\n" + (record.exc_text or "") for record in caplog.records
    )
    assert body == "Search results:\nhttps://fallback.test"
    assert seen["auth"] == f"Bearer {probe}"
    assert probe not in body
    assert probe not in trace
    assert probe not in log_text
    events = [e for e in ((rt.store.full_trace(trace_id) or {}).get("events") or []) if e.get("name") == "web_search.tavily.fallback"]
    assert events
    assert probe not in str(events)


def test_keychain_value_redacted_from_logs_traces_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = _probe()
    shaped = _shape_fixture()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    stop_egress_sampler()
    log_path = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log_path))
    maybe_install_egress_logger()
    caplog.set_level(logging.DEBUG)
    leaked = f"token {probe} {shaped} in message"
    rt = nb_tracing.get_tracing(_tracing_settings(tmp_path))
    assert rt is not None
    with rt.turn(source="test", channel="test", chat_id="1", user_message="search") as turn:
        register_tavily_key_redaction(probe)
        register_tavily_key_redaction(shaped)
        assert probe not in tavily_search._scrub_secret_text(leaked)
        assert shaped not in redact_secrets(leaked)
        assert shaped not in tavily_search._scrub_secret_text(leaked)
        trace_id = turn.trace_id
        turn.user_message = leaked
        turn.final_reply = leaked
        exc_text = tavily_search._scrub_secret_text(
            f"{httpx.ConnectError(f'failed auth {probe} {shaped}')}"
        )
        assert probe not in exc_text
        assert shaped not in exc_text
        logging.getLogger("hearth.test.tavily").error("log %s", leaked)
    raw = json.dumps(rt.store.full_trace(trace_id))
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert probe not in raw
    assert shaped not in raw
    assert probe not in log_text
    assert shaped not in log_text
    if log_path.exists():
        logged = log_path.read_text(encoding="utf-8")
        assert probe not in logged
        assert shaped not in logged


def test_daily_cap_triggers_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ddgs_reset: None,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    _keychain(monkeypatch, _probe())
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
    _DDGS.outcomes = {"duckduckgo": [{"href": "https://free.test"}]}
    body = runtime.search_web_sync("two")
    assert body == "Search results:\nhttps://free.test"
    assert len(posts) == 1


def test_failed_tavily_does_not_consume_daily_quota(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ddgs_reset: None,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    _keychain(monkeypatch, _probe())
    monkeypatch.setenv("HEARTH_NB_TAVILY_DAILY_CAP", "1")
    reset_tavily_daily_counter_for_tests()
    posts: list[str] = []

    def _fail_post(*_a, **_k) -> httpx.Response:
        posts.append("fail")
        raise httpx.ConnectError("boom")

    monkeypatch.setattr("hearth_nb.tavily_search.httpx.post", _fail_post)
    _DDGS.outcomes = {"duckduckgo": [{"href": "https://free.test"}]}
    assert runtime.search_web_sync("one") == "Search results:\nhttps://free.test"
    _DDGS.outcomes = {"duckduckgo": [{"href": "https://free.test/two"}]}
    assert runtime.search_web_sync("two") == "Search results:\nhttps://free.test/two"
    assert len(posts) == 2


def test_daily_cap_checked_before_keychain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_TAVILY_DAILY_CAP", "1")
    reset_tavily_daily_counter_for_tests()
    path = tmp_path / "data" / "nb" / "tavily_daily.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"day": date.today().isoformat(), "count": 1}), encoding="utf-8")

    def _keychain_fail(*_a, **_k: object) -> subprocess.CompletedProcess[str]:
        pytest.fail("keychain must not run when daily cap is already reached")

    monkeypatch.setattr("hearth_nb.tavily_search.subprocess.run", _keychain_fail)
    reason = tavily_search.tavily_search_urls("hello")[1]
    assert reason and "daily cap" in reason


def test_counter_file_is_private_after_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import stat

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_TAVILY_ENABLED_ENV, "1")
    _keychain(monkeypatch, _probe())
    reset_tavily_daily_counter_for_tests()

    def _ok_post(*_a, **_k) -> httpx.Response:
        url = "https://api.tavily.com/search"
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"results": [{"url": "https://tavily.test"}]},
        )

    monkeypatch.setattr("hearth_nb.tavily_search.httpx.post", _ok_post)
    urls, _ = tavily_search.tavily_search_urls("hello")
    assert urls
    counter = tmp_path / "data" / "nb" / "tavily_daily.json"
    assert counter.is_file()
    assert stat.S_IMODE(counter.stat().st_mode) == 0o600


def test_hearth_tavily_env_overrides_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _probe()
    monkeypatch.setenv(HEARTH_TAVILY_API_KEY_ENV, probe)
    monkeypatch.setenv("TAVILY_API_KEY", "ignored-other-var")
    captured = _keychain(monkeypatch, "keychain-should-not-run")
    assert load_tavily_api_key() == probe
    assert captured == []


def test_env_values_other_than_hearth_tavily_are_not_key_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _probe()
    for name in _ENV_KEY_NAMES:
        if name == HEARTH_TAVILY_API_KEY_ENV:
            continue
        monkeypatch.setenv(name, probe)
    captured = _keychain(monkeypatch, None)
    assert load_tavily_api_key() is None
    assert captured == [_KEYCHAIN_ARGV]
    assert probe not in " ".join(repr(cmd) for cmd in captured)


def test_keychain_subprocess_list_is_literal(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _keychain(monkeypatch, None)
    assert load_tavily_api_key() is None
    assert captured == [_KEYCHAIN_ARGV]


def test_tool_path_flag_off_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "false")
    out = asyncio.run(SearchWebTool().execute("hello"))
    assert "disabled" in str(out)
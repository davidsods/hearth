"""Hermetic coverage for research step deadlines and early completion."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import hearth_nb.research_turn as research
from hearth_nb.app import HearthSettings
from hearth_nb.web_search_runtime import (
    HttpsFetchResult,
    clear_eval_web_transport,
    install_eval_web_transport,
)

TOPIC = "checked baggage fees"
QUESTIONS = ["What are the published fees?", "When do fees apply?", "Where are fees listed?"]
URLS = [f"https://hearth-eval-fixture.example/page-{i}" for i in range(6)]
CLAIM = "Checked baggage fees are twelve dollars."
SECOND_CLAIM = "Published rates apply to standard baggage."


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv(research.HEARTH_NB_RESEARCH_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    yield HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1/",
        ollama_model="test",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="0",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path,
    )
    clear_eval_web_transport()


@pytest.fixture
def model_hooks():
    async def plan(topic, settings):
        return QUESTIONS

    async def extract(question, url, plain, settings):
        return [(CLAIM, url), (SECOND_CLAIM, url)]

    plan_token = research._PLAN_HOOK.set(plan)
    extract_token = research._EXTRACT_HOOK.set(extract)
    try:
        yield
    finally:
        research._PLAN_HOOK.reset(plan_token)
        research._EXTRACT_HOOK.reset(extract_token)


@pytest.fixture
def fake_ollama(settings, slow_step, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    delayed_request_seen = threading.Event()
    stop = threading.Event()

    class OllamaHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/api/chat":
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            user = request["messages"][1]["content"]
            if user.startswith("User research topic:"):
                output = {"sub_questions": QUESTIONS}
                slow = slow_step == "plan"
            else:
                url = user.split("Source URL (must appear on every claim): ", 1)[1].splitlines()[0]
                output = {"facts": [{"claim": CLAIM, "source_url": url}]}
                slow = slow_step == "extract" and url == URLS[0]
            if slow:
                delayed_request_seen.set()
                stop.wait(2.0)
            body = json.dumps({"message": {"content": json.dumps(output)}}).encode()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), OllamaHandler) as server:
        local_settings = replace(
            settings, ollama_base_url=f"http://127.0.0.1:{server.server_port}/v1/"
        )
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield local_settings, delayed_request_seen
        finally:
            stop.set()
            server.shutdown()
            thread.join()


async def _fetch_page(url):
    return HttpsFetchResult(ok=True, text=f"{CLAIM}\n{SECOND_CLAIM}")


def _run(settings):
    return asyncio.run(
        asyncio.wait_for(research.run_research_turn(f"research {TOPIC}", settings=settings), timeout=5)
    )


def _assert_report(result, urls):
    assert result.ok and not result.partial
    assert result.reason == "ok"
    body, sources = result.reply.split("\nSources:\n", 1)
    assert [line.rsplit("(", 1)[1].rstrip(")") for line in sources.splitlines()] == urls
    for index in range(1, len(urls) + 1):
        assert f"[{index}]" in body


def test_default_time_limits():
    assert research.MAX_WALL_SECONDS == 300.0
    assert research.PLAN_STEP_TIMEOUT_SECONDS == 30.0
    assert research.SEARCH_STEP_TIMEOUT_SECONDS == 20.0
    assert research.FETCH_STEP_TIMEOUT_SECONDS == 15.0
    assert research.EXTRACT_STEP_TIMEOUT_SECONDS == 25.0
    assert research.STOP_AFTER_DISTINCT_SOURCES == 3


@pytest.mark.parametrize("slow_step", ["plan", "extract"])
def test_slow_ollama_recovers_with_cited_report(fake_ollama, slow_step, monkeypatch):
    settings, delayed_request_seen = fake_ollama
    monkeypatch.setattr(research, f"{slow_step.upper()}_STEP_TIMEOUT_SECONDS", 0.4)
    searches = []

    async def search(query, *, max_results=5):
        searches.append(query)
        return "\n".join(URLS[:5])

    install_eval_web_transport(search, _fetch_page)
    started = time.monotonic()
    result = _run(settings)
    assert time.monotonic() - started < 120
    assert delayed_request_seen.is_set()
    if slow_step == "plan":
        assert searches == [f"What are the key facts about {TOPIC}?"]
        _assert_report(result, URLS[:3])
    else:
        assert searches == QUESTIONS[:1]
        _assert_report(result, URLS[1:4])


def test_slow_search_and_fetch_are_skipped(settings, model_hooks, monkeypatch):
    monkeypatch.setattr(research, "SEARCH_STEP_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(research, "FETCH_STEP_TIMEOUT_SECONDS", 0.03)
    searches = []
    fetches = []
    cancelled = []

    async def search(query, *, max_results=5):
        searches.append(query)
        if query == QUESTIONS[0]:
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cancelled.append("search")
                raise
            return URLS[4]
        return "\n".join(URLS[:4])

    async def fetch(url):
        fetches.append(url)
        if url == URLS[0]:
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cancelled.append("fetch")
                raise
        return await _fetch_page(url)

    install_eval_web_transport(search, fetch)
    result = _run(settings)
    assert cancelled == ["search", "fetch"]
    assert searches == QUESTIONS[:2]
    assert fetches == URLS[:4]
    _assert_report(result, URLS[1:4])


@pytest.mark.parametrize("fetch_cap", [3, 12])
def test_stop_after_three_distinct_sources(settings, model_hooks, monkeypatch, fetch_cap):
    monkeypatch.setattr(research, "MAX_FETCHES", fetch_cap)
    searches = []
    fetches = []

    async def search(query, *, max_results=5):
        searches.append(query)
        return "\n".join(URLS[:5])

    async def fetch(url):
        fetches.append(url)
        return await _fetch_page(url)

    install_eval_web_transport(search, fetch)
    result = _run(settings)
    assert searches == QUESTIONS[:1]
    assert fetches == URLS[:3]
    _assert_report(result, URLS[:3])
    assert result.reply.count(SECOND_CLAIM) == 3


@pytest.mark.parametrize("prior_evidence", [False, True])
def test_wall_deadline_ends_with_honest_message(settings, model_hooks, monkeypatch, prior_evidence):
    monkeypatch.setattr(research, "MAX_WALL_SECONDS", 0.15)
    searches = []
    fetches = []

    async def search(query, *, max_results=5):
        searches.append(query)
        return "\n".join(URLS[:2]) if prior_evidence else URLS[1]

    async def fetch(url):
        fetches.append(url)
        if url == URLS[1]:
            await asyncio.sleep(1)
        return await _fetch_page(url)

    install_eval_web_transport(search, fetch)
    result = _run(settings)
    assert searches == QUESTIONS[:1]
    assert fetches == (URLS[:2] if prior_evidence else [URLS[1]])
    assert result.partial
    if prior_evidence:
        assert result.reason == "partial"
        assert result.reply.startswith(research._BUDGET_PARTIAL)
        assert f"({URLS[0]})" in result.reply
    else:
        assert result.reason == "no_citations"
        assert result.reply == research._BUDGET_EMPTY

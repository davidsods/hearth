"""Hermetic coverage for research step deadlines and early completion."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest

import hearth_nb.research_turn as research
import hearth_nb.web_search_runtime as runtime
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
    slow_body_started = threading.Event()
    real_chat = research.ollama_json_chat

    class SlowBody(httpx.AsyncByteStream):
        def __init__(self, body):
            self.body = body

        async def __aiter__(self):
            slow_body_started.set()
            # Every chunk arrives within the read timeout, but the whole body exceeds it.
            for offset in range(0, len(self.body), 20):
                yield self.body[offset : offset + 20]
                await asyncio.sleep(0.1)

    async def handle(request):
        assert request.url.path == "/api/chat"
        user = json.loads(request.content)["messages"][1]["content"]
        if user.startswith("User research topic:"):
            output = {"sub_questions": QUESTIONS}
            slow = slow_step == "plan"
        else:
            url = user.split("Source URL (must appear on every claim): ", 1)[1].splitlines()[0]
            output = {"facts": [{"claim": CLAIM, "source_url": url}]}
            slow = slow_step == "extract" and url == URLS[0]
        body = json.dumps({"message": {"content": json.dumps(output)}}).encode()
        if slow:
            return httpx.Response(
                200, headers={"Content-Type": "application/json"}, stream=SlowBody(body)
            )
        return httpx.Response(200, content=body)

    async def chat(*args, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await real_chat(*args, client=client, **kwargs)

    monkeypatch.setattr(research, "ollama_json_chat", chat)
    return settings, slow_body_started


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
    settings, slow_body_started = fake_ollama
    monkeypatch.setattr(research, f"{slow_step.upper()}_STEP_TIMEOUT_SECONDS", 0.4)
    searches = []

    async def search(query, *, max_results=5):
        searches.append(query)
        return "\n".join(URLS[:5])

    install_eval_web_transport(search, _fetch_page)
    result = _run(settings)
    assert slow_body_started.is_set()
    if slow_step == "plan":
        assert searches == [f"What are the key facts about {TOPIC}?"]
        _assert_report(result, URLS[:3])
    else:
        assert searches == QUESTIONS[:1]
        _assert_report(result, URLS[1:4])


@pytest.mark.parametrize("step", ["plan", "extract"])
def test_hook_result_after_cancellation_is_ignored(settings, monkeypatch, step):
    monkeypatch.setattr(research, f"{step.upper()}_STEP_TIMEOUT_SECONDS", 0.03)
    late_result = QUESTIONS if step == "plan" else [(CLAIM, URLS[0])]
    cancelled = []

    async def hook(*args):
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.append(True)
            await asyncio.sleep(0.01)
            return late_result

    budget = research.ResearchBudget(time.monotonic() + 5)
    if step == "plan":
        token = research._PLAN_HOOK.set(hook)
        try:
            assert asyncio.run(research._plan_sub_questions(TOPIC, settings, budget)) == (
                research._fallback_plan(TOPIC)
            )
        finally:
            research._PLAN_HOOK.reset(token)
    else:
        token = research._EXTRACT_HOOK.set(hook)
        source = research.FetchedSource(URLS[0], "Fixture", CLAIM)
        try:
            assert asyncio.run(research._extract_facts(TOPIC, source, settings, budget)) == []
        finally:
            research._EXTRACT_HOOK.reset(token)
    assert cancelled == [True]


@pytest.mark.parametrize("step", ["plan", "extract"])
def test_turn_returns_while_cancelled_hook_keeps_running(settings, model_hooks, monkeypatch, step):
    step_timeout = 0.03
    monkeypatch.setattr(research, f"{step.upper()}_STEP_TIMEOUT_SECONDS", step_timeout)
    original_extract = research._EXTRACT_HOOK.get()
    hook_tasks = []

    async def search(query, *, max_results=5):
        return "\n".join(URLS[:4])

    async def run():
        release = asyncio.Event()
        cancelled = asyncio.Event()

        async def hook(*args):
            if step == "extract" and args[1] != URLS[0]:
                return await original_extract(*args)
            hook_tasks.append(asyncio.current_task())
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cancelled.set()
                await asyncio.wait_for(release.wait(), timeout=1)
                if step == "plan":
                    return QUESTIONS
                return [(CLAIM, URLS[0])]

        hook_var = research._PLAN_HOOK if step == "plan" else research._EXTRACT_HOOK
        token = hook_var.set(hook)
        try:
            started = time.monotonic()
            result = await research.run_research_turn(f"research {TOPIC}", settings=settings)
            assert time.monotonic() - started < step_timeout + 0.3
            assert cancelled.is_set()
            assert not hook_tasks[0].done()
            _assert_report(result, URLS[:3] if step == "plan" else URLS[1:4])
        finally:
            hook_var.reset(token)
            release.set()
            if hook_tasks and hook_tasks[0] is not asyncio.current_task():
                await asyncio.wait(hook_tasks)

    install_eval_web_transport(search, _fetch_page)
    asyncio.run(run())


def test_plan_hook_context_is_isolated(settings, model_hooks):
    original_extract = research._EXTRACT_HOOK.get()

    async def plan(topic, settings):
        assert research._EXTRACT_HOOK.get() is original_extract
        research._EXTRACT_HOOK.set(None)
        return QUESTIONS

    async def search(query, *, max_results=5):
        assert research._EXTRACT_HOOK.get() is original_extract
        assert runtime.web_step_timeout() <= research.SEARCH_STEP_TIMEOUT_SECONDS
        return "\n".join(URLS[:3])

    async def run():
        result = await research.run_research_turn(f"research {TOPIC}", settings=settings)
        assert research._EXTRACT_HOOK.get() is original_extract
        assert runtime.WEB_STEP_DEADLINE.get() is None
        _assert_report(result, URLS[:3])

    install_eval_web_transport(search, _fetch_page)
    token = research._PLAN_HOOK.set(plan)
    try:
        asyncio.run(run())
    finally:
        research._PLAN_HOOK.reset(token)


def test_threaded_search_stops_rotating_at_deadline(monkeypatch):
    step_timeout = 0.1
    monkeypatch.setattr(research, "SEARCH_STEP_TIMEOUT_SECONDS", step_timeout)
    monkeypatch.setenv("HEARTH_NB_TAVILY_ENABLED", "0")
    def free_search(query, *, max_results):
        return runtime._ddgs_rotation(query, max_results=max_results, proxy=None)

    monkeypatch.setattr(runtime, "_free_engine_search_sync", free_search)
    monkeypatch.setattr(runtime, "ddgs_rotation_backends", lambda: ("first", "second"))
    attempts = []

    class BlockingDDGS:
        def __init__(self, *, timeout, proxy):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def text(self, query, *, max_results, backend):
            assert threading.current_thread() is not threading.main_thread()
            attempts.append((backend, self.timeout))
            time.sleep(min(self.timeout, step_timeout) + 0.01)
            raise RuntimeError("read timeout")

    monkeypatch.setattr("ddgs.DDGS", BlockingDDGS)
    budget = research.ResearchBudget(time.monotonic() + 5)
    body = asyncio.run(research._search_step(TOPIC, budget, None))
    assert body == runtime.SEARCH_ALL_BACKENDS_FAILED_MESSAGE
    [(backend, timeout)] = attempts  # asyncio.run drains the worker pool.
    assert backend == "first"
    assert 0 < timeout <= step_timeout


@pytest.mark.parametrize("proxy", [False, True])
def test_threaded_fetch_stops_following_redirects_at_deadline(monkeypatch, proxy):
    step_timeout = 0.1
    monkeypatch.setattr(research, "FETCH_STEP_TIMEOUT_SECONDS", step_timeout)
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443" if proxy else "")
    client_class = httpx.Client
    requests = []

    def request_handler(request):
        assert threading.current_thread() is not threading.main_thread()
        timeouts = request.extensions["timeout"]
        requests.append(timeouts)
        time.sleep(min(timeouts["read"], step_timeout) + 0.01)
        return httpx.Response(302, headers={"Location": URLS[1]})

    def client(**kwargs):
        kwargs.pop("proxy", None)
        kwargs["transport"] = httpx.MockTransport(request_handler)
        return client_class(**kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    budget = research.ResearchBudget(time.monotonic() + 5)
    assert asyncio.run(research._fetch_step(URLS[0], budget, None)) is None
    [timeouts] = requests
    assert all(0 < timeout <= step_timeout for timeout in timeouts.values())


def test_slow_egress_dns_counts_against_step_and_span_closes(monkeypatch):
    from hearth_nb import egress_enforce, egress_policy

    monkeypatch.setattr(research, "FETCH_STEP_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(egress_enforce, "egress_enforce_enabled", lambda: True)
    monkeypatch.setattr(egress_enforce, "_proxy_ipc_enabled", lambda: False)
    entered = threading.Event()
    release = threading.Event()
    phases = []
    fetches = []

    def pin_hosts(hosts):
        assert hosts == {"hearth-eval-fixture.example"}
        entered.set()
        assert release.wait(2)
        return frozenset()

    async def fetch(url):
        fetches.append(url)
        return await _fetch_page(url)

    async def run():
        try:
            budget = research.ResearchBudget(time.monotonic() + 5)
            assert await research._fetch_step(URLS[0], budget, None) is None
            assert entered.is_set()
            assert [phase for phase, _, _ in phases] == ["start"]
        finally:
            release.set()

    def log_phase(phase, tool, *, call_id, **kwargs):
        phases.append((phase, tool, call_id))

    monkeypatch.setattr(egress_enforce, "_pin_hosts", pin_hosts)
    monkeypatch.setattr(egress_policy, "log_tool_phase", log_phase)
    monkeypatch.setattr(research, "fetch_https_page_result", fetch)
    asyncio.run(run())
    assert not fetches
    assert [(phase, tool) for phase, tool, _ in phases] == [
        ("start", "research_web_page"),
        ("end", "research_web_page"),
    ]
    assert phases[0][2] == phases[1][2]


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


@pytest.mark.parametrize("proxy", [False, True])
@pytest.mark.parametrize("shared_target", [False, True])
def test_stop_counts_final_redirect_urls(settings, model_hooks, monkeypatch, proxy, shared_target):
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443" if proxy else "")
    client_class = httpx.Client
    fetches = []
    targets = [f"https://hearth-eval-fixture.example/article-{i}" for i in range(5)]
    if shared_target:
        targets[1:3] = [targets[0] + "/", targets[0] + "#section"]
    redirects = dict(zip(URLS[:5], targets))

    def request_handler(request):
        url = str(request.url)
        if url in redirects:
            fetches.append(url)
            return httpx.Response(302, headers={"Location": redirects[url]})
        return httpx.Response(200, text=f"{CLAIM}\n{SECOND_CLAIM}")

    def client(**kwargs):
        kwargs.pop("proxy", None)
        kwargs["transport"] = httpx.MockTransport(request_handler)
        return client_class(**kwargs)

    async def search(query, *, max_results=5):
        return "\n".join(URLS[:5])

    monkeypatch.setattr(httpx, "Client", client)
    install_eval_web_transport(search, None)
    result = _run(settings)
    expected_urls = URLS[:5] if shared_target else URLS[:3]
    assert fetches == expected_urls
    _assert_report(result, expected_urls)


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

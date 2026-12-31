"""HEA-286a: cancellation drains turn resources and still propagates."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMResponse, ToolCallRequest
from nanobot.utils.llm_runtime import GenerationSettings

from hearth_nb import app
from hearth_nb.browser.backend import (
    FakeBrowserBackend,
    reset_browser_backend_for_tests,
    set_browser_backend_for_tests,
)
from hearth_nb.browser.runtime import browser_session, set_browser_session
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.tools.web import ResearchWebPageTool
from hearth_nb.turn_policy import TurnRoute

_URL = "https://example.com/page"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    fake = Mock(spec=app.HearthOllamaProvider)
    fake.generation = GenerationSettings(max_tokens=256)
    fake.estimate_prompt_tokens.return_value = (100, "fixture")
    fake.chat_stream_with_retry.return_value = LLMResponse(content="Fixture reply.")
    monkeypatch.setattr(app, "_provider", lambda *_: fake)
    return fake


@pytest.fixture
def browser_backend(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    backend = FakeBrowserBackend()
    monkeypatch.setattr(backend, "close", AsyncMock(wraps=backend.close))
    set_browser_backend_for_tests(backend)
    try:
        yield backend
    finally:
        reset_browser_backend_for_tests()


async def _chat(
    prompt: str, registry: ToolRegistry, *, route: TurnRoute = TurnRoute(), prefetch_eligible: bool = False
) -> str:
    try:
        return await app.chat(prompt, registry=registry, turn_route=route, prefetch_eligible=prefetch_eligible)
    finally:
        # ContextVars must be inspected in the task that ran chat.
        assert get_reminder_turn_context() is None
        assert browser_session() is None


def _start_browser_turn(provider: Mock, backend: FakeBrowserBackend, monkeypatch, *, prefetch: bool):
    opening = asyncio.Event()

    async def open_url(url, *, tool, scope):
        assert url == _URL
        assert browser_session() is backend
        assert get_reminder_turn_context() is not None
        if prefetch:
            provider.chat_stream_with_retry.assert_not_awaited()
        opening.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(backend, "open_url", open_url)
    provider.chat_stream_with_retry.return_value = LLMResponse(
        content=None,
        tool_calls=[ToolCallRequest("open", "browser_open", {"url": _URL})],
        finish_reason="tool_calls",
    )
    registry = ToolRegistry()
    registry.register(BrowserOpenTool())
    route = TurnRoute(tool_allowlist=frozenset({"browser_open"})) if prefetch else TurnRoute()
    task = asyncio.create_task(
        _chat(f"Open {_URL} in your browser", registry, route=route, prefetch_eligible=prefetch)
    )
    return task, opening


@pytest.mark.parametrize("prefetch", [False, True], ids=["model-tool", "prefetch"])
def test_cancel_during_browser_open(provider, browser_backend, monkeypatch, prefetch) -> None:
    async def run() -> None:
        task, opening = _start_browser_turn(provider, browser_backend, monkeypatch, prefetch=prefetch)
        await asyncio.wait_for(opening.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        browser_backend.close.assert_awaited_once()
        provider.aclose.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("resource", ["browser", "provider"])
@pytest.mark.parametrize("prefetch", [False, True], ids=["model-tool", "prefetch"])
def test_cancel_again_during_close(provider, browser_backend, monkeypatch, resource, prefetch) -> None:
    async def run() -> None:
        closing = asyncio.Event()
        release_close = asyncio.Event()
        closed = asyncio.Event()

        async def slow_close() -> None:
            closing.set()
            await release_close.wait()
            closed.set()

        close = browser_backend.close if resource == "browser" else provider.aclose
        close.side_effect = slow_close
        task, opening = _start_browser_turn(provider, browser_backend, monkeypatch, prefetch=prefetch)
        try:
            await asyncio.wait_for(opening.wait(), timeout=5)
            task.cancel()
            await asyncio.wait_for(closing.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)  # Deliver the second cancellation while close is blocked.
            if resource == "browser":
                assert not closed.is_set()
                provider.aclose.assert_not_called()
        finally:
            release_close.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
        browser_backend.close.assert_awaited_once()
        provider.aclose.assert_awaited_once()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


@pytest.mark.parametrize(
    "close_fails", [False, True], ids=["close-succeeds", "close-fails"]
)
def test_cancel_during_url_prefetch(provider, monkeypatch, close_fails) -> None:
    monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    if close_fails:
        provider.aclose.side_effect = RuntimeError("provider close failed")

    async def run() -> None:
        fetching = asyncio.Event()

        async def research(url: str) -> None:
            assert url == _URL
            assert get_reminder_turn_context() is not None
            fetching.set()
            await asyncio.Event().wait()

        tool = ResearchWebPageTool()
        monkeypatch.setattr(tool, "execute", research)
        registry = ToolRegistry()
        registry.register(tool)
        task = asyncio.create_task(_chat(f"Fetch {_URL} and summarize it", registry))
        await asyncio.wait_for(fetching.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        provider.aclose.assert_awaited_once()
        provider.chat_stream_with_retry.assert_not_awaited()

    asyncio.run(run())


def test_cancel_during_browser_close_with_provider_close_error(provider, browser_backend) -> None:
    async def run() -> None:
        closing = asyncio.Event()
        release_close = asyncio.Event()

        async def close_browser() -> None:
            closing.set()
            await release_close.wait()

        async def chat() -> str:
            set_browser_session(browser_backend)
            return await _chat("Hello", ToolRegistry())

        browser_backend.close.side_effect = close_browser
        provider.aclose.side_effect = RuntimeError("provider close failed")
        task = asyncio.create_task(chat())
        try:
            await asyncio.wait_for(closing.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            provider.aclose.assert_not_called()
        finally:
            release_close.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        browser_backend.close.assert_awaited_once()
        provider.aclose.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("prompt", "reply"),
    [("Hello", "Hello! How can I help?"), ("Tell me a joke", "Fixture reply.")],
    ids=["early-handler", "agent-loop"],
)
def test_normal_turn_closes_provider_once(provider, prompt, reply) -> None:
    assert asyncio.run(_chat(prompt, ToolRegistry())) == reply
    provider.aclose.assert_awaited_once()


def test_greeting_while_handling_child_task_cancellation(provider) -> None:
    async def run() -> None:
        child = asyncio.create_task(asyncio.sleep(0))
        child.cancel()
        try:
            await child
        except asyncio.CancelledError:
            assert await _chat("Hello", ToolRegistry()) == "Hello! How can I help?"

    asyncio.run(run())
    provider.aclose.assert_awaited_once()


def test_greeting_after_handling_own_task_cancellation(provider) -> None:
    async def run() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)

        assert await _chat("Hello", ToolRegistry()) == "Hello! How can I help?"

    asyncio.run(run())
    provider.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    "cancel_target",
    [
        "hearth_nb.turn.pipeline.prefetch_urls_for_turn",
        "hearth_nb.turn.handlers.agent_loop.AgentRunner.run",
    ],
    ids=["prefetch", "agent-loop"],
)
def test_child_task_cancellation_survives_provider_close_error(
    provider, monkeypatch, cancel_target
) -> None:
    async def await_cancelled_child(*_args) -> None:
        child = asyncio.create_task(asyncio.sleep(0))
        child.cancel("child cancelled")
        await child

    monkeypatch.setattr(cancel_target, await_cancelled_child)
    provider.aclose.side_effect = RuntimeError("provider close failed")

    with pytest.raises(asyncio.CancelledError, match="child cancelled"):
        asyncio.run(_chat("Tell me a joke", ToolRegistry()))
    provider.aclose.assert_awaited_once()


@pytest.mark.parametrize("normal_teardown", [False, True], ids=["repeated-stop", "normal-teardown"])
def test_hea726_stop_all_drains_concurrent_chat_turns(monkeypatch, tmp_path, normal_teardown) -> None:
    from hearth_nb.eval_recorded_reply import EvalRecordedStep, arm_eval_script, reset_eval_script
    from hearth_nb.runtime_control import stop_all

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_EGRESS_EVAL_MODE", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "0")

    async def run() -> None:
        urls = (f"{_URL}/one", f"{_URL}/two")
        later_url = f"{_URL}/later"
        running_urls = urls[1:] if normal_teardown else urls
        opening = {url: asyncio.Event() for url in running_urls}
        opened: list[str] = []
        interrupted: set[str] = set()
        closing = asyncio.Event()
        release = asyncio.Event()
        closed = 0

        class BlockingBrowser(FakeBrowserBackend):
            async def open_url(self, url, *, tool, scope):
                opened.append(url)
                page = await super().open_url(url, tool=tool, scope=scope)
                if url in opening:
                    opening[url].set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        interrupted.add(url)
                        raise
                return page

            async def close(self):
                nonlocal closed
                closing.set()
                await release.wait()
                await super().close()
                closed += 1

        backend = BlockingBrowser()
        set_browser_backend_for_tests(backend)

        async def turn(url: str) -> str:
            steps = [EvalRecordedStep(tool_name="browser_open", tool_arguments={"url": url})]
            prompt = f"Open {url} in your browser"
            if url in opening:
                steps.append(EvalRecordedStep(tool_name="browser_open", tool_arguments={"url": later_url}))
                prompt += f", then open {later_url}"
            steps.append(EvalRecordedStep(content="Browser work finished."))
            script = arm_eval_script(steps)
            try:
                registry = ToolRegistry()
                registry.register(BrowserOpenTool())
                return await app.chat(
                    prompt,
                    chat_id=url,
                    registry=registry,
                )
            finally:
                reset_eval_script(script)

        turns = [asyncio.create_task(turn(url)) for url in urls]
        stops = []
        try:
            async with asyncio.timeout(10):
                for started in opening.values():
                    await started.wait()
                if normal_teardown:
                    await closing.wait()
                assert backend.page is not None
                # Race the stop result against the start of teardown. This also fails
                # promptly when there are no registered turns.
                stop = asyncio.create_task(stop_all())
                stops.append(stop)
                close_started = asyncio.create_task(closing.wait())
                try:
                    await asyncio.wait({stop, close_started}, return_when=asyncio.FIRST_COMPLETED)
                    assert closing.is_set(), "Stop All returned before any turn began teardown"
                    assert not stop.done(), "Stop All returned while browser close was blocked"
                finally:
                    close_started.cancel()
                    await asyncio.gather(close_started, return_exceptions=True)
                if not normal_teardown:
                    repeated_stop = asyncio.create_task(stop_all())
                    stops.append(repeated_stop)
                    await asyncio.sleep(0)  # Let the second stop reach its wait.
                    assert not repeated_stop.done(), "Repeated stop returned while browser close was blocked"
                    assert [task.cancelling() for task in turns] == [1, 1]
                release.set()
                assert await asyncio.gather(*stops) == [2] * len(stops)
                assert interrupted == set(running_urls)
                assert set(opened) == set(urls)
                assert closed == 2
                assert backend.page is None
                for url, task in zip(urls, turns, strict=True):
                    if url in opening:
                        with pytest.raises(asyncio.CancelledError):
                            await task
                    else:
                        assert await task == "Browser work finished."
                assert await stop_all() == 0
                assert await _chat("Hello", ToolRegistry()) == "Hello! How can I help?"
        finally:
            release.set()
            for task in turns:
                if not task.done() and not task.cancelling():
                    task.cancel()
            results = await asyncio.gather(*turns, *stops, return_exceptions=True)
            reset_browser_backend_for_tests()
            for result in results:
                if isinstance(result, Exception):
                    raise result

    asyncio.run(run())

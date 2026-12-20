"""HEA-331: turn cleanup follow-ups from HEA-326 (cancel-safe cleanup)."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from nanobot.utils.llm_runtime import GenerationSettings

from hearth_nb import app
from hearth_nb.browser import backend as backend_mod
from hearth_nb.browser import profile as profile_mod
from hearth_nb.browser.backend import PlaywrightBrowserBackend
from hearth_nb.browser.runtime import browser_session
from hearth_nb.reminders.runtime import (
    ReminderTurnContext,
    get_reminder_turn_context,
    set_reminder_turn_context,
)
from hearth_nb.turn import completion
from hearth_nb.turn_policy import TurnRoute


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    fake = Mock(spec=app.HearthOllamaProvider)

    async def regex_route(*_args, **_kwargs):
        return TurnRoute()

    # Keep prepare hermetic: never call the live Ollama intent classifier.
    monkeypatch.setattr(app, "resolve_turn_route", regex_route)
    monkeypatch.setattr("hearth_nb.intent_router.resolve_turn_route", regex_route)
    fake.generation = GenerationSettings(max_tokens=256)
    fake.estimate_prompt_tokens.return_value = (100, "fixture")
    monkeypatch.setattr(app, "_provider", lambda *_: fake)
    return fake


# --- 1. Cancel during Playwright startup -----------------------------------------------


class _FakePlaywright:
    def __init__(self) -> None:
        self.stopped = 0

    async def stop(self) -> None:
        await asyncio.sleep(0.01)  # real Playwright stop suspends until the driver exits
        self.stopped += 1


def _install_fake_playwright(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    started = asyncio.Event()
    release = asyncio.Event()
    driver = _FakePlaywright()

    class _Manager:
        async def start(self) -> _FakePlaywright:
            started.set()
            await release.wait()
            return driver

    module = types.ModuleType("playwright.async_api")
    module.async_playwright = lambda: _Manager()  # type: ignore[attr-defined]
    package = types.ModuleType("playwright")
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", module)
    monkeypatch.setattr(backend_mod.sys, "platform", "darwin")
    profiles: list[Path] = []

    def new_profile() -> Path:
        path = tmp_path / f"profile-{len(profiles)}"
        path.mkdir()
        profiles.append(path)
        return path

    monkeypatch.setattr(backend_mod, "new_ephemeral_browser_profile_dir", new_profile)
    monkeypatch.setattr(
        backend_mod, "remove_ephemeral_browser_profile_dir", profile_mod.remove_ephemeral_browser_profile_dir
    )
    return started, release, driver, profiles


@pytest.mark.parametrize("cancels", [1, 2])
def test_cancel_during_playwright_startup_still_stops_driver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cancels: int
) -> None:
    async def run() -> None:
        started, release, driver, profiles = _install_fake_playwright(monkeypatch, tmp_path)
        backend = PlaywrightBrowserBackend()
        opening = asyncio.create_task(backend._ensure())
        await asyncio.wait_for(started.wait(), timeout=5)
        for _ in range(cancels):
            opening.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert backend._playwright is None

        closing = asyncio.create_task(backend.close())
        await asyncio.sleep(0)
        closing.cancel()  # teardown keeps waiting for close; close must keep waiting for start
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert driver.stopped == 1
        assert profiles and not profiles[0].exists()
        assert backend._profile_dir is None

    asyncio.run(run())


def test_playwright_startup_failure_during_close_removes_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        started, release, driver, profiles = _install_fake_playwright(monkeypatch, tmp_path)
        backend = PlaywrightBrowserBackend()
        opening = asyncio.create_task(backend._ensure())
        await asyncio.wait_for(started.wait(), timeout=5)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        release.set()
        await backend.close()
        assert driver.stopped == 1
        assert not profiles[0].exists()

    asyncio.run(run())


def test_hung_playwright_startup_is_bounded_and_cancelled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        started, _release, _driver, profiles = _install_fake_playwright(monkeypatch, tmp_path)
        monkeypatch.setattr(backend_mod, "_PLAYWRIGHT_START_CLOSE_TIMEOUT_S", 0.05)
        backend = PlaywrightBrowserBackend()
        opening = asyncio.create_task(backend._ensure())
        await asyncio.wait_for(started.wait(), timeout=5)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        start = backend._playwright_start
        assert start is not None and not start.done()

        await asyncio.wait_for(backend.close(), timeout=5)
        await asyncio.sleep(0)
        assert start.cancelled()
        assert profiles and not profiles[0].exists()
        assert backend._profile_dir is None
        assert backend._playwright is None
        assert backend._playwright_start is None

    asyncio.run(run())


def test_playwright_stop_error_propagates_after_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        started, release, driver, profiles = _install_fake_playwright(monkeypatch, tmp_path)

        async def failing_stop() -> None:
            await asyncio.sleep(0)
            raise RuntimeError("driver stop failed")

        driver.stop = failing_stop  # type: ignore[method-assign]
        backend = PlaywrightBrowserBackend()
        opening = asyncio.create_task(backend._ensure())
        await asyncio.wait_for(started.wait(), timeout=5)
        release.set()
        await asyncio.sleep(0)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        with pytest.raises(RuntimeError, match="driver stop failed"):
            await backend.close()
        assert profiles and not profiles[0].exists()
        assert backend._playwright is None

    asyncio.run(run())


def test_playwright_stop_error_does_not_mask_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        started, release, driver, profiles = _install_fake_playwright(monkeypatch, tmp_path)

        async def failing_stop() -> None:
            await asyncio.sleep(0.01)
            raise RuntimeError("driver stop failed")

        driver.stop = failing_stop  # type: ignore[method-assign]
        backend = PlaywrightBrowserBackend()
        opening = asyncio.create_task(backend._ensure())
        await asyncio.wait_for(started.wait(), timeout=5)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        closing = asyncio.create_task(backend.close())
        await asyncio.sleep(0)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert profiles and not profiles[0].exists()

    asyncio.run(run())


# --- 2. Goal-request path in prepare_turn_context ---------------------------------------


def test_cancel_during_goal_request_completion_tears_down(
    provider: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.turn import completion as completion_mod

    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")
    real_complete = completion_mod.complete_handler_path
    entered = asyncio.Event()

    async def slow_complete(ctx, result, **kwargs):
        entered.set()
        await asyncio.Event().wait()
        return await real_complete(ctx, result, **kwargs)

    monkeypatch.setattr(completion_mod, "complete_handler_path", slow_complete)
    torn: list[Any] = []
    real_teardown = completion_mod.teardown_turn

    async def spy_teardown(ctx, **kwargs):
        torn.append(ctx)
        await real_teardown(ctx, **kwargs)

    monkeypatch.setattr(completion_mod, "teardown_turn", spy_teardown)

    async def run() -> None:
        task = asyncio.create_task(app.chat("What are my goals?", chat_id="hea331-goal"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(torn) == 1
        assert torn[0].turn_torn_down
        provider.aclose.assert_not_awaited()  # goal path never creates the turn provider

    asyncio.run(run())


def test_goal_request_normal_reply_unchanged(provider: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")

    async def run() -> None:
        reply = await app.chat("What are my goals?", chat_id="hea331-goal-normal")
        assert reply == "You have no saved goals."
        assert get_reminder_turn_context() is None

    asyncio.run(run())


# --- 3. approval-pending / undo returns in app.chat --------------------------------------


class _SlowCloseSession:
    def __init__(self) -> None:
        self.closing = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = 0

    async def close(self) -> None:
        self.closing.set()
        await self.release.wait()
        self.closed += 1


def _install_turn_state(monkeypatch: pytest.MonkeyPatch) -> _SlowCloseSession:
    from hearth_nb.browser.runtime import set_browser_session

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="hea331", user_turn_text="undo", untrusted_document_text=None, source_message_id=None)
    )
    session = _SlowCloseSession()
    set_browser_session(session)
    return session


def _fake_early_prepare(monkeypatch: pytest.MonkeyPatch, path: str, seen: dict[str, Any]):
    from hearth_nb.turn import prepare as prepare_mod

    real_prepare = prepare_mod.prepare_turn_context

    async def fake_prepare(*args, **kwargs):
        ctx, _approval, _redact, _undo = await real_prepare(*args, **kwargs)
        seen["session"] = _install_turn_state(monkeypatch)
        if path == "undo":
            return ctx, None, False, "Undone."
        return ctx, "Approve?", False, None

    monkeypatch.setattr(prepare_mod, "prepare_turn_context", fake_prepare)


async def _chat_observing(seen: dict[str, Any]) -> str:
    try:
        return await app.chat("undo", chat_id="hea331")
    finally:
        # ContextVars belong to the task that ran chat; inspect them here.
        seen["reminder"] = get_reminder_turn_context()
        seen["browser"] = browser_session()


@pytest.mark.parametrize("path", ["undo", "approval"])
@pytest.mark.parametrize("cancels", [1, 3])
def test_cancel_during_early_return_reset_still_cleans(
    provider: Mock, monkeypatch: pytest.MonkeyPatch, path: str, cancels: int
) -> None:
    seen: dict[str, Any] = {}
    _fake_early_prepare(monkeypatch, path, seen)

    async def run() -> None:
        task = asyncio.create_task(_chat_observing(seen))
        while "session" not in seen:
            await asyncio.sleep(0)
        session: _SlowCloseSession = seen["session"]
        await asyncio.wait_for(session.closing.wait(), timeout=5)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        session.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.closed == 1
        assert seen["reminder"] is None
        assert seen["browser"] is None

    asyncio.run(run())


@pytest.mark.parametrize("path", ["undo", "approval"])
def test_early_return_normal_cleans_caller_context(
    provider: Mock, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    seen: dict[str, Any] = {}
    _fake_early_prepare(monkeypatch, path, seen)

    async def run() -> None:
        task = asyncio.create_task(_chat_observing(seen))
        while "session" not in seen:
            await asyncio.sleep(0)
        session: _SlowCloseSession = seen["session"]
        await asyncio.wait_for(session.closing.wait(), timeout=5)
        session.release.set()
        reply = await task
        assert reply in {"Undone.", "Approve?"}
        assert session.closed == 1
        assert seen["reminder"] is None
        assert seen["browser"] is None

    asyncio.run(run())


@pytest.mark.parametrize("path", ["undo", "approval"])
def test_cancel_during_early_return_reset_does_not_mark_delivered(
    provider: Mock, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    seen: dict[str, Any] = {}
    _fake_early_prepare(monkeypatch, path, seen)
    marks: list[str] = []
    monkeypatch.setattr(
        app, "_mark_direct_chat_confirm_delivered_if_outbound", lambda *a, **k: marks.append("m")
    )

    async def run() -> None:
        task = asyncio.create_task(_chat_observing(seen))
        while "session" not in seen:
            await asyncio.sleep(0)
        session: _SlowCloseSession = seen["session"]
        await asyncio.wait_for(session.closing.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        session.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert marks == []
        assert seen["reminder"] is None

    asyncio.run(run())

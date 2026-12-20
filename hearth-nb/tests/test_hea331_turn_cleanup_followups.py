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


def _install_turn_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="hea331", user_turn_text="undo", untrusted_document_text=None, source_message_id=None)
    )


@pytest.mark.parametrize("path", ["undo", "approval"])
@pytest.mark.parametrize("cancels", [1, 3])
def test_cancel_during_early_return_reset_still_cleans(
    provider: Mock, monkeypatch: pytest.MonkeyPatch, path: str, cancels: int
) -> None:
    from hearth_nb.turn import prepare as prepare_mod

    closing = asyncio.Event()
    release = asyncio.Event()
    closed: list[int] = []

    async def slow_close() -> None:
        closing.set()
        await release.wait()
        closed.append(1)

    monkeypatch.setattr(completion, "_close_browser_turn_session_if_enabled", slow_close)
    real_prepare = prepare_mod.prepare_turn_context

    async def fake_prepare(*args, **kwargs):
        ctx, _approval, _redact, _undo = await real_prepare(*args, **kwargs)
        _install_turn_state(monkeypatch)
        if path == "undo":
            return ctx, None, False, "Undone."
        return ctx, "Approve?", False, None

    monkeypatch.setattr(prepare_mod, "prepare_turn_context", fake_prepare)

    async def run() -> None:
        task = asyncio.create_task(app.chat("undo", chat_id="hea331"))
        await asyncio.wait_for(closing.wait(), timeout=5)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed == [1]
        assert get_reminder_turn_context() is None
        assert browser_session() is None

    asyncio.run(run())


@pytest.mark.parametrize("path", ["undo", "approval"])
def test_early_return_normal_resets_once(
    provider: Mock, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from hearth_nb.turn import prepare as prepare_mod

    resets: list[int] = []
    real_reset = completion.reset_prepare_turn_installations

    async def counting_reset(ctx):
        resets.append(1)
        await real_reset(ctx)

    monkeypatch.setattr(completion, "reset_prepare_turn_installations", counting_reset)
    real_prepare = prepare_mod.prepare_turn_context

    async def fake_prepare(*args, **kwargs):
        ctx, _approval, _redact, _undo = await real_prepare(*args, **kwargs)
        if path == "undo":
            return ctx, None, False, "Undone."
        return ctx, "Approve?", False, None

    monkeypatch.setattr(prepare_mod, "prepare_turn_context", fake_prepare)

    async def run() -> None:
        reply = await app.chat("undo", chat_id="hea331")
        assert reply in {"Undone.", "Approve?"}
        assert resets == [1]

    asyncio.run(run())

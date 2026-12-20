"""HEA-350: the hold_browser_session expiry timer tolerates a None session and teardown races."""

import asyncio
from unittest.mock import AsyncMock

from hearth_nb.browser import runtime
from hearth_nb.browser.runtime import hold_browser_session, take_browser_session

KEY = ("chat", "user")


def _fast_timers(monkeypatch, loop, delay=0.01):
    """Shrink the 300s hold timer so expiry can be observed without waiting."""
    real = loop.call_later

    def call_later(when, callback, *args, **kwargs):
        return real(delay if when >= 300 else when, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", call_later)


def _capture_loop_errors(loop):
    errors = []
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    return errors


def _held_handle(loop):
    held = runtime._HELD.get((loop, KEY))
    return held[1] if held else None


def test_hold_none_session_expiry_does_not_raise(monkeypatch):
    async def flow():
        loop = asyncio.get_running_loop()
        _fast_timers(monkeypatch, loop)
        errors = _capture_loop_errors(loop)
        hold_browser_session(KEY, None)
        assert _held_handle(loop) is not None
        await asyncio.sleep(0.05)
        assert (loop, KEY) not in runtime._HELD
        assert errors == [], errors
        assert take_browser_session(KEY) is None

    asyncio.run(flow())


def test_expiry_callback_after_teardown_took_session_is_noop(monkeypatch):
    async def flow():
        loop = asyncio.get_running_loop()
        errors = _capture_loop_errors(loop)
        session = AsyncMock()
        scheduled = []
        real = loop.call_later

        def call_later(when, callback, *args, **kwargs):
            scheduled.append((callback, args))
            return real(when, callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_later", call_later)
        hold_browser_session(KEY, session)
        handle = _held_handle(loop)
        assert take_browser_session(KEY) is session  # teardown takes it and cancels the timer
        assert handle.cancelled()
        # Simulate the timer having fired just before teardown cancelled it.
        callback, args = scheduled[-1]
        callback(*args)
        await asyncio.sleep(0)
        session.close.assert_not_awaited()
        assert errors == [], errors

    asyncio.run(flow())


def test_expiry_closes_held_session_once(monkeypatch):
    async def flow():
        loop = asyncio.get_running_loop()
        _fast_timers(monkeypatch, loop)
        errors = _capture_loop_errors(loop)
        session = AsyncMock()
        hold_browser_session(KEY, session)
        await asyncio.sleep(0.05)
        session.close.assert_awaited_once()
        assert (loop, KEY) not in runtime._HELD
        assert errors == [], errors

    asyncio.run(flow())


def test_none_hold_replacing_live_session_closes_previous_and_expires_cleanly(monkeypatch):
    async def flow():
        loop = asyncio.get_running_loop()
        _fast_timers(monkeypatch, loop)
        errors = _capture_loop_errors(loop)
        live = AsyncMock()
        hold_browser_session(KEY, live)
        hold_browser_session(KEY, None)
        await asyncio.sleep(0.05)
        live.close.assert_awaited_once()
        assert (loop, KEY) not in runtime._HELD
        assert errors == [], errors

    asyncio.run(flow())

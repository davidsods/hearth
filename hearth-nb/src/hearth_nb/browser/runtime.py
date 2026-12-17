"""Per-turn browser session state (HEA-227)."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass

from hearth_nb.browser.evidence import PageObservation
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.flags import nb_browser_actions_enabled

_BROWSER_SCOPE: contextvars.ContextVar[BrowserHostScope | None] = contextvars.ContextVar(
    "hearth_nb_browser_scope",
    default=None,
)
_SESSION: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "hearth_nb_browser_session",
    default=None,
)
_HELD: dict[tuple, tuple[object, asyncio.AbstractEventLoop, asyncio.TimerHandle]] = {}


@dataclass(frozen=True)
class BrowserTurnContext:
    user_turn_text: str


def begin_browser_turn(
    user_turn_text: str, *, page_observations: list[PageObservation] | None = None,
    approval_key: tuple | None = None,
) -> None:
    _BROWSER_SCOPE.set(
        BrowserHostScope(user_turn_text=user_turn_text, page_observations=page_observations)
    )
    if nb_browser_actions_enabled() and approval_key:
        held = _HELD.get(approval_key)
        set_browser_session(held[0] if held and held[1] is asyncio.get_running_loop() else None)


def browser_host_scope() -> BrowserHostScope | None:
    return _BROWSER_SCOPE.get()


def set_browser_session(session: object | None) -> None:
    _SESSION.set(session)


def browser_session() -> object | None:
    return _SESSION.get()


def hold_browser_session(key: tuple, session: object) -> None:
    loop = asyncio.get_running_loop()
    previous = _HELD.pop(key, None)
    if previous is not None:
        previous[2].cancel()
        if previous[0] is not session and previous[1].is_running():
            asyncio.run_coroutine_threadsafe(previous[0].close(), previous[1])

    def expire() -> None:
        _HELD.pop(key, None)
        loop.create_task(session.close())

    _HELD[key] = (session, loop, loop.call_later(300, expire))


def held_browser_session(key: tuple):
    return _HELD.get(key)


async def close_browser_turn_session() -> None:
    session = _SESSION.get()
    _SESSION.set(None)
    _BROWSER_SCOPE.set(None)
    if session is None or any(session is held[0] for held in _HELD.values()):
        return
    close = getattr(session, "close", None)
    if close is not None:
        maybe = close()
        if hasattr(maybe, "__await__"):
            closing = asyncio.ensure_future(maybe)
            cancellation = None
            while True:
                try:
                    await asyncio.shield(closing)
                    break
                except asyncio.CancelledError as exc:
                    cancellation = exc
                    if closing.cancelled():
                        break
                except Exception:
                    if cancellation is None:
                        raise
                    break
            if cancellation is not None:
                raise cancellation

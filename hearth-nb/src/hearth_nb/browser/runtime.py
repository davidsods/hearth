"""Per-turn browser session state (HEA-227)."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass

from hearth_nb.browser.scope import BrowserHostScope

_BROWSER_SCOPE: contextvars.ContextVar[BrowserHostScope | None] = contextvars.ContextVar(
    "hearth_nb_browser_scope",
    default=None,
)
_SESSION: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "hearth_nb_browser_session",
    default=None,
)


@dataclass(frozen=True)
class BrowserTurnContext:
    user_turn_text: str


def begin_browser_turn(user_turn_text: str) -> None:
    _BROWSER_SCOPE.set(BrowserHostScope(user_turn_text=user_turn_text))


def browser_host_scope() -> BrowserHostScope | None:
    return _BROWSER_SCOPE.get()


def set_browser_session(session: object | None) -> None:
    _SESSION.set(session)


def browser_session() -> object | None:
    return _SESSION.get()


async def close_browser_turn_session() -> None:
    session = _SESSION.get()
    _SESSION.set(None)
    _BROWSER_SCOPE.set(None)
    if session is None:
        return
    close = getattr(session, "close", None)
    if close is not None:
        maybe = close()
        if hasattr(maybe, "__await__"):
            closing = asyncio.ensure_future(maybe)
            cancelled = False
            while True:
                try:
                    await asyncio.shield(closing)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if closing.done():
                        break
                except BaseException:
                    if not cancelled:
                        raise
                    break
            if cancelled:
                if not closing.cancelled():
                    closing.exception()
                raise asyncio.CancelledError

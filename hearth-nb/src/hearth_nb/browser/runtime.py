"""Per-turn browser session state (HEA-227)."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass

from hearth_nb.browser.evidence import PageObservation
from hearth_nb.browser.scope import BrowserHostScope

_BROWSER_SCOPE: contextvars.ContextVar[BrowserHostScope | None] = contextvars.ContextVar(
    "hearth_nb_browser_scope",
    default=None,
)
_SESSION: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "hearth_nb_browser_session",
    default=None,
)
_CHAT_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hearth_nb_browser_chat_id", default=None,
)


@dataclass(frozen=True)
class BrowserTurnContext:
    user_turn_text: str


def begin_browser_turn(
    user_turn_text: str, *, page_observations: list[PageObservation] | None = None,
    chat_id: str | None = None,
) -> None:
    _CHAT_ID.set(chat_id)
    _BROWSER_SCOPE.set(
        BrowserHostScope(user_turn_text=user_turn_text, page_observations=page_observations)
    )


def browser_host_scope() -> BrowserHostScope | None:
    return _BROWSER_SCOPE.get()


def browser_chat_id() -> str | None:
    return _CHAT_ID.get()


def set_browser_session(session: object | None) -> None:
    _SESSION.set(session)


def browser_session() -> object | None:
    return _SESSION.get()


async def close_browser_turn_session() -> None:
    session = _SESSION.get()
    _SESSION.set(None)
    _BROWSER_SCOPE.set(None)
    _CHAT_ID.set(None)
    if session is None:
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

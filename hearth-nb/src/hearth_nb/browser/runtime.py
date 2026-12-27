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
_HELD: dict[tuple[asyncio.AbstractEventLoop, tuple[str, str]], tuple[object, asyncio.TimerHandle]] = {}


@dataclass(frozen=True)
class BrowserTurnContext:
    user_turn_text: str


SIGNED_IN_OWNER_ONLY = (
    "TOOL_ERROR: The signed-in Hearth browser is only available for your own typed message in your private chat."
)


def begin_browser_turn(
    user_turn_text: str, *, page_observations: list[PageObservation] | None = None,
    owner_typed_private_turn: bool = False,
) -> None:
    scope = BrowserHostScope(user_turn_text=user_turn_text, page_observations=page_observations)
    scope.owner_typed_private_turn = owner_typed_private_turn
    _BROWSER_SCOPE.set(scope)


def signed_in_profile_turn_refusal() -> str:
    """HEA-292: the signed-in profile serves only the owner's own typed private-chat turn."""
    from hearth_nb.flags import nb_browser_signed_in_profile_enabled

    if not nb_browser_signed_in_profile_enabled():
        return ""
    scope = browser_host_scope()
    return "" if scope is not None and getattr(scope, "owner_typed_private_turn", False) else SIGNED_IN_OWNER_ONLY


def browser_host_scope() -> BrowserHostScope | None:
    return _BROWSER_SCOPE.get()


def set_browser_session(session: object | None) -> None:
    _SESSION.set(session)


def browser_session() -> object | None:
    return _SESSION.get()


def restore_browser_turn(scope: BrowserHostScope, session: object, observations: list[PageObservation]) -> None:
    scope.page_observations = observations
    _BROWSER_SCOPE.set(scope)
    set_browser_session(session)


def take_browser_session(key: tuple[str, str]) -> object | None:
    if held := _HELD.pop((asyncio.get_running_loop(), key), None):
        held[1].cancel()
        return held[0]


def _expire_held_browser_session(key: tuple[str, str]) -> None:
    # HEA-350: a hold may store no session (browser_session() can be None), and teardown may have
    # already taken it, so expiry must tolerate None instead of raising in the timer callback.
    if (session := take_browser_session(key)) is not None:
        asyncio.get_running_loop().create_task(session.close())


def hold_browser_session(key: tuple[str, str], session: object) -> None:
    loop = asyncio.get_running_loop()
    if (previous := take_browser_session(key)) and previous is not session:
        loop.create_task(previous.close())
    _HELD[loop, key] = session, loop.call_later(300, _expire_held_browser_session, key)


async def close_browser_turn_session() -> None:
    session = _SESSION.get()
    scope = _BROWSER_SCOPE.get()
    _SESSION.set(None)
    _BROWSER_SCOPE.set(None)
    if session is None:
        return
    for key in [key for key, (held, _) in _HELD.items() if held is session]:
        if not (scope and scope.handoff):
            return
        _, timer = _HELD.pop(key)
        timer.cancel()
    if getattr(session, "manual_control", False) is True:
        return  # The takeover owns teardown until the user responds.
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

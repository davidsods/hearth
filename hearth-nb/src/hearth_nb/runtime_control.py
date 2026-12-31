"""Internal controls for turns running on the process's chat event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext


@dataclass
class _ActiveTurn:
    context: TurnContext
    finished: asyncio.Future[None]
    cancel_requested: bool = False


_active_turns: dict[asyncio.Task[Any], _ActiveTurn] = {}


@contextmanager
def track_turn(ctx: TurnContext) -> Iterator[None]:
    """Keep the turn registered through teardown, even when its caller keeps running."""
    task = asyncio.current_task()
    assert task is not None
    finished = asyncio.get_running_loop().create_future()
    _active_turns[task] = _ActiveTurn(ctx, finished)
    try:
        yield
    finally:
        del _active_turns[task]
        finished.set_result(None)


async def stop_all() -> int:
    """Stop running turns and wait for the entire active snapshot to finish.

    Call from a separate control task. A tracked turn would wait for itself.
    """
    turns = tuple(_active_turns.items())
    if not turns:
        return 0
    for task, turn in turns:
        if turn.context.turn_torn_down or turn.cancel_requested:
            continue
        turn.cancel_requested = True
        task.cancel()
    # Waiting on the boundary avoids waiting for unrelated work in the caller.
    # asyncio.wait leaves the completion signals intact if the control task is cancelled.
    await asyncio.wait([turn.finished for _, turn in turns])
    return len(turns)

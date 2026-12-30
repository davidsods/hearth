"""Internal controls for turns running on the process's chat event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

_active_turns: dict[asyncio.Task[Any], asyncio.Future[None]] = {}


@contextmanager
def track_turn() -> Iterator[None]:
    """Keep the turn registered through teardown, even when its caller keeps running."""
    task = asyncio.current_task()
    assert task is not None
    finished = asyncio.get_running_loop().create_future()
    _active_turns[task] = finished
    try:
        yield
    finally:
        del _active_turns[task]
        finished.set_result(None)


async def stop_all() -> int:
    """Cancel the active snapshot and wait for teardown from a separate control task."""
    turns = tuple(_active_turns.items())
    if not turns:
        return 0
    for task, _ in turns:
        task.cancel()
    # Waiting on the boundary avoids waiting for unrelated work in the caller.
    # asyncio.wait leaves the completion signals intact if the control task is cancelled.
    await asyncio.wait([finished for _, finished in turns])
    return len(turns)

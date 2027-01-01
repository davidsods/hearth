"""Fixed, turn-scoped status events for the internal Mac chat adapter."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class MacChatProgress:
    request_id: str
    label: str


ProgressCallback = Callable[[MacChatProgress], None]

_STATUS_BY_TOOL = {
    "search_web": "Searching the web…",
    "research_web_page": "Reading page…",
}

_tool_start: ContextVar[Callable[[str], None] | None] = ContextVar("mac_tool_start", default=None)


@contextmanager
def mac_progress_scope(request_id: str, callback: ProgressCallback | None) -> Iterator[None]:
    def emit(tool_name: str) -> None:
        if callback is not None:
            callback(MacChatProgress(request_id, _STATUS_BY_TOOL.get(tool_name, "Working…")))

    token = _tool_start.set(emit if callback is not None else None)
    try:
        yield
    finally:
        # Child tasks may retain a copy of the context after the turn ends.
        callback = None
        _tool_start.reset(token)


def notify_mac_tool_start(tool_name: str) -> None:
    if (emit := _tool_start.get()) is not None:
        emit(tool_name)

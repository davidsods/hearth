"""Per-chat Telegram message batching and mid-turn interrupt (HEA-55).

Uses stdlib asyncio only (no extra OSS). Debounce pattern is standard for chat
bots; nanobot-ai 0.4.2 exposes a FIFO bus only (no inbound batching).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from nanobot.bus.events import InboundMessage

from hearth_nb.action_verify import _LOOKUP_TOOLS, _catalog_real
from hearth_nb.approvals import ApprovalGate
from hearth_nb.integrity_hook import TurnIntegrityState

HEARTH_NB_MESSAGE_BATCHING_ENABLED_ENV = "HEARTH_NB_MESSAGE_BATCHING_ENABLED"
HEARTH_NB_BATCH_WINDOW_MS_ENV = "HEARTH_NB_BATCH_WINDOW_MS"
_DEFAULT_BATCH_WINDOW_MS = 1500

logger = logging.getLogger(__name__)

DeliverFn = Callable[
    [InboundMessage, list[TurnIntegrityState] | None],
    Awaitable[None],
]
ClockFn = Callable[[], float]


def message_batching_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_MESSAGE_BATCHING_ENABLED_ENV)


def batch_window_ms() -> int:
    raw = (os.environ.get(HEARTH_NB_BATCH_WINDOW_MS_ENV) or "").strip()
    if not raw:
        return _DEFAULT_BATCH_WINDOW_MS
    try:
        return max(0, int(raw))
    except ValueError:
        return _DEFAULT_BATCH_WINDOW_MS


def join_inbound_text(messages: Sequence[InboundMessage]) -> str:
    parts = [str(m.content or "").strip() for m in messages]
    return "\n".join(p for p in parts if p)


def merge_inbound_messages(messages: Sequence[InboundMessage]) -> InboundMessage:
    if not messages:
        raise ValueError("merge_inbound_messages requires at least one message")
    first = messages[0]
    if len(messages) == 1:
        return first
    combined = join_inbound_text(messages)
    meta = dict(first.metadata or {})
    ids: list[object] = []
    for msg in messages:
        raw = (msg.metadata or {}).get("message_id")
        if raw is not None:
            ids.append(raw)
    if ids:
        meta["message_ids"] = ids
        meta["message_id"] = ids[-1]
    return InboundMessage(
        channel=first.channel,
        sender_id=first.sender_id,
        chat_id=first.chat_id,
        content=combined,
        media=list(first.media or []),
        metadata=meta,
        session_key_override=first.session_key_override,
        session_generation=first.session_generation,
        require_existing_session=first.require_existing_session,
    )


def is_batchable_inbound(message: InboundMessage, gate: ApprovalGate) -> bool:
    """Callbacks and turns while an approval is pending are never batched."""
    chat_id = str(message.chat_id)
    meta = dict(message.metadata or {})
    if meta.get("is_callback"):
        return False
    if gate.has_pending(chat_id):
        return False
    text = str(message.content or "").strip()
    return bool(text)


def turn_blocks_interrupt(
    integrity: TurnIntegrityState | None,
    gate: ApprovalGate,
    chat_id: str,
) -> bool:
    """True when the active turn must not be cancelled."""
    if gate.has_pending(chat_id):
        return True
    if integrity is None:
        return False
    if integrity.finalized:
        return True
    for rec in integrity.tool_results:
        if rec.status == "approval_required":
            return True
        if rec.status == "ok" and rec.name not in _LOOKUP_TOOLS and _catalog_real(rec.name):
            return True
    return False


@dataclass
class _ChatLane:
    queue: deque[InboundMessage] = field(default_factory=deque)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task[None] | None = None

    def pop(self) -> InboundMessage:
        message = self.queue.popleft()
        if not self.queue:
            self.ready.clear()
        return message


class ChatTurnCoordinator:
    """Debounces bursts per chat and restarts turns before side effects land."""

    def __init__(
        self,
        gate: ApprovalGate,
        *,
        deliver: DeliverFn,
        window_ms: int | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        self._gate = gate
        self._deliver = deliver
        self._window_s = (window_ms if window_ms is not None else batch_window_ms()) / 1000.0
        self._clock = clock or time.monotonic
        self._lanes: dict[str, _ChatLane] = {}

    async def submit(self, message: InboundMessage) -> None:
        chat_id = str(message.chat_id)
        lane = self._lanes.get(chat_id)
        if lane is None:
            lane = _ChatLane()
            self._lanes[chat_id] = lane
        lane.queue.append(message)
        lane.ready.set()
        if lane.worker is None or lane.worker.done():
            lane.worker = asyncio.create_task(
                self._worker(chat_id, lane),
                name=f"hearth-nb-chat-{chat_id}",
            )

    async def _worker(self, chat_id: str, lane: _ChatLane) -> None:
        while lane.queue:
            first = lane.pop()
            try:
                if not is_batchable_inbound(first, self._gate):
                    await self._deliver(first, None)
                    continue
                batch = await self._collect_debounce(lane, first)
                await self._run_turn_with_interrupt(chat_id, lane, batch)
            except Exception:
                logger.exception("telegram delivery failed")
        del self._lanes[chat_id]

    async def _collect_debounce(
        self, lane: _ChatLane, first: InboundMessage
    ) -> list[InboundMessage]:
        batch = [first]
        deadline = self._clock() + self._window_s
        while (timeout := deadline - self._clock()) > 0:
            try:
                if not lane.queue:
                    await asyncio.wait_for(lane.ready.wait(), timeout)
            except asyncio.TimeoutError:
                break
            if not is_batchable_inbound(lane.queue[0], self._gate):
                break
            batch.append(lane.pop())
            deadline = self._clock() + self._window_s
        return batch

    async def _run_turn_with_interrupt(
        self, chat_id: str, lane: _ChatLane, batch: list[InboundMessage]
    ) -> None:
        while True:
            integrity_box: list[TurnIntegrityState] = []
            deliver_task = asyncio.create_task(
                self._deliver(merge_inbound_messages(batch), integrity_box),
                name=f"hearth-nb-deliver-{chat_id}",
            )
            # Only the lane worker dequeues. If readiness and delivery coincide,
            # the next message stays queued for the following turn.
            ready_task = asyncio.create_task(lane.ready.wait())
            try:
                await asyncio.wait(
                    {deliver_task, ready_task}, return_when=asyncio.FIRST_COMPLETED
                )
                integrity = integrity_box[0] if integrity_box else None
                if (
                    deliver_task.done()
                    or turn_blocks_interrupt(integrity, self._gate, chat_id)
                    or not is_batchable_inbound(lane.queue[0], self._gate)
                ):
                    await deliver_task
                    return

                deliver_task.cancel()
                await asyncio.gather(deliver_task, return_exceptions=True)
                while lane.queue and is_batchable_inbound(lane.queue[0], self._gate):
                    batch.append(lane.pop())
            finally:
                ready_task.cancel()
                if not deliver_task.done():
                    deliver_task.cancel()
                await asyncio.gather(ready_task, deliver_task, return_exceptions=True)


async def serve_inbound_batched(
    consume_inbound: Callable[[], Awaitable[InboundMessage]],
    coordinator: ChatTurnCoordinator,
) -> None:
    while True:
        message = await consume_inbound()
        await coordinator.submit(message)

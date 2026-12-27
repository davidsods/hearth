"""Per-chat Telegram message batching and mid-turn interrupt (HEA-55).

Uses stdlib asyncio only (no extra OSS). Debounce pattern is standard for chat
bots; nanobot-ai 0.4.2 exposes a FIFO bus only (no inbound batching).
"""

from __future__ import annotations

import asyncio
import weakref
import contextlib
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from nanobot.bus.events import InboundMessage

from hearth_nb.action_verify import _LOOKUP_TOOLS, _catalog_real
from hearth_nb.approvals import ApprovalGate
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.voice import voice_actions_enabled

HEARTH_NB_MESSAGE_BATCHING_ENABLED_ENV = "HEARTH_NB_MESSAGE_BATCHING_ENABLED"
HEARTH_NB_BATCH_WINDOW_MS_ENV = "HEARTH_NB_BATCH_WINDOW_MS"
_DEFAULT_BATCH_WINDOW_MS = 1500

SleepFn = Callable[[float], Awaitable[None]]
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


# HEA-333: browser-prefetch eligibility is bound to the identity of the exact
# InboundMessage the Telegram text adapter published, never to metadata. A
# ``prefetch_eligible`` metadata key (from any caller, channel or copied metadata)
# is always stripped, and copying an eligible message's metadata onto another
# message grants nothing. Entries disappear when the message is garbage collected.
_ADAPTER_PREFETCH_MESSAGES: dict[
    int, tuple[weakref.ReferenceType[InboundMessage], str, str]
] = {}


def _prefetch_fingerprint(message: InboundMessage) -> tuple[str, str]:
    # The single-message merge strips each part, so compare stripped text.
    return str(message.content or "").strip(), str(message.chat_id)


def _store_adapter_prefetch_eligible(message: InboundMessage) -> None:
    """Internal: bind eligibility to this exact message object and its text/chat.

    Fresh grants are minted only by the strict Telegram text handler
    (``telegram._mint_text_adapter_prefetch_eligible``); batching may only transfer
    an existing grant via ``transfer_adapter_prefetch_eligible``.
    """
    key = id(message)

    def _forget(_ref: weakref.ReferenceType[InboundMessage], key: int = key) -> None:
        _ADAPTER_PREFETCH_MESSAGES.pop(key, None)

    _ADAPTER_PREFETCH_MESSAGES[key] = (weakref.ref(message, _forget), *_prefetch_fingerprint(message))


def transfer_adapter_prefetch_eligible(source: InboundMessage, target: InboundMessage) -> None:
    """Carry an existing adapter grant from ``source`` to ``target``; never mints a new one."""
    if telegram_prefetch_eligible(source):
        _store_adapter_prefetch_eligible(target)


def telegram_prefetch_eligible(message: InboundMessage) -> bool:
    """True only for the adapter-published message (or its single-message merge), unchanged."""
    entry = _ADAPTER_PREFETCH_MESSAGES.get(id(message))
    return (
        entry is not None
        and entry[0]() is message
        and message.channel == "telegram"
        and entry[1:] == _prefetch_fingerprint(message)
    )


def strip_untrusted_prefetch_eligibility(meta: dict) -> None:
    """Drop any ``prefetch_eligible`` metadata key; eligibility never lives in metadata."""
    meta.pop("prefetch_eligible", None)


def _memory_reply_fields(message: InboundMessage) -> tuple:
    return (message.channel, message.content, message.sender_id, message.chat_id,
            *((message.metadata or {}).get(key) for key in ("user_id", "message_id", "reply_to_message_id")))

def bind_memory_reply(message: InboundMessage) -> None:
    message._memory_reply = weakref.ref(message), _memory_reply_fields(message)

def memory_reply_target(message: InboundMessage) -> int | None:
    # A metadata copy or shallow object copy cannot transfer the adapter's grant.
    owner, fields = getattr(message, "_memory_reply", (None, None))
    return fields[-1] if owner and owner() is message and fields == _memory_reply_fields(message) else None


def merge_inbound_messages(messages: Sequence[InboundMessage]) -> InboundMessage:
    if not messages:
        raise ValueError("merge_inbound_messages requires at least one message")
    first = messages[0]
    combined = join_inbound_text(messages)
    meta = dict(first.metadata or {})
    meta["telegram_batched"] = len(messages) > 1
    # A batched turn is never one allowlisted message, so it never prefetches.
    # HEA-333 intended false negatives (fail-closed): batches, bold/formatted text,
    # groups and protected content stay ineligible under the strict Telegram allowlist.
    strip_untrusted_prefetch_eligibility(meta)
    carry_prefetch = len(messages) == 1 and telegram_prefetch_eligible(first)
    ids: list[object] = []
    for msg in messages:
        msg_meta = msg.metadata or {}
        # Approval checks must see untrusted provenance from every message.
        for key in ("telegram_forwarded", "inbound_voice", "inbound_audio", "voice_low_confidence"):
            if msg_meta.get(key):
                meta[key] = True
        if not msg_meta.get("user_id", msg.sender_id):
            meta["user_id"] = None
        raw = msg_meta.get("message_id")
        if raw is not None:
            ids.append(raw)
    if ids:
        meta["message_ids"] = ids
        meta["message_id"] = ids[-1]
    merged = InboundMessage(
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
    if carry_prefetch:
        # Only a single-message merge keeps the adapter's proof, bound to the new object.
        transfer_adapter_prefetch_eligible(first, merged)
    if len(messages) == 1 and memory_reply_target(first):
        bind_memory_reply(merged)
    return merged


def is_batchable_inbound(message: InboundMessage, gate: ApprovalGate) -> bool:
    """Callbacks and turns while an approval is pending are never batched."""
    chat_id = str(message.chat_id)
    meta = dict(message.metadata or {})
    if meta.get("is_callback"):
        return False
    if voice_actions_enabled():
        from hearth_nb.voice.actions import VOICE_REVIEW

        if meta.get("voice_action_request") or VOICE_REVIEW.fullmatch(str(message.content or "")):
            return False
    if gate.has_pending(chat_id):
        return False
    text = str(message.content or "").strip()
    if telegram_prefetch_eligible(message) or memory_reply_target(message):
        from hearth_nb.memory_learn import memory_learn_enabled, memory_offer_answer

        if memory_learn_enabled() and memory_offer_answer(text) is not None:
            return False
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


async def _settle_get(task: asyncio.Task[InboundMessage]) -> list[InboundMessage]:
    """Cancel a pending queue.get(); return the message if it already completed.

    A bare ``task.cancel()`` on a finished get() silently drops the message
    (e.g. the next test-bot case sent right as the previous turn finishes).
    """
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
    if task.done() and not task.cancelled() and task.exception() is None:
        return [task.result()]
    return []


@dataclass
class _ChatLane:
    lock: asyncio.Lock
    queue: asyncio.Queue[InboundMessage]
    worker: asyncio.Task[None] | None = None
    integrity: TurnIntegrityState | None = None
    busy: bool = False


class ChatTurnCoordinator:
    """Debounces bursts per chat and restarts turns before side effects land."""

    def __init__(
        self,
        gate: ApprovalGate,
        *,
        deliver: DeliverFn,
        window_ms: int | None = None,
        sleep: SleepFn | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        self._gate = gate
        self._deliver = deliver
        self._window_s = (window_ms if window_ms is not None else batch_window_ms()) / 1000.0
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic
        self._lanes: dict[str, _ChatLane] = {}

    @property
    def busy(self) -> bool:
        return any(
            lane.busy or not lane.queue.empty()
            for lane in self._lanes.values() if lane.worker is not None and not lane.worker.done()
        )

    def _lane(self, chat_id: str) -> _ChatLane:
        lane = self._lanes.get(chat_id)
        if lane is None:
            lane = _ChatLane(lock=asyncio.Lock(), queue=asyncio.Queue())
            self._lanes[chat_id] = lane
        return lane

    async def submit(self, message: InboundMessage) -> None:
        chat_id = str(message.chat_id)
        lane = self._lane(chat_id)
        async with lane.lock:
            if lane.worker is None or lane.worker.done():
                lane.worker = asyncio.create_task(
                    self._worker(chat_id),
                    name=f"hearth-nb-chat-{chat_id}",
                )
            await lane.queue.put(message)

    async def _worker(self, chat_id: str) -> None:
        lane = self._lane(chat_id)
        while True:
            lane.busy = False
            first = await lane.queue.get()
            lane.busy = True
            assert isinstance(first, InboundMessage)
            if not is_batchable_inbound(first, self._gate):
                await self._deliver(first, None)
                continue
            batch = await self._collect_debounce(lane, [first])
            while batch:
                merged = merge_inbound_messages(batch)
                extra = await self._run_turn_with_interrupt(chat_id, merged)
                if not extra:
                    break
                batch = await self._collect_debounce(lane, extra)

    async def _collect_debounce(
        self,
        lane: _ChatLane,
        seed: list[InboundMessage],
    ) -> list[InboundMessage]:
        batch = list(seed)
        deadline = self._clock() + self._window_s
        while True:
            timeout = deadline - self._clock()
            if timeout <= 0:
                break
            try:
                item = await asyncio.wait_for(lane.queue.get(), timeout)
            except asyncio.TimeoutError:
                break
            assert isinstance(item, InboundMessage)
            if not is_batchable_inbound(item, self._gate):
                await self._deliver(item, None)
                continue
            batch.append(item)
            deadline = self._clock() + self._window_s
        return batch

    async def _run_turn_with_interrupt(
        self,
        chat_id: str,
        merged: InboundMessage,
    ) -> list[InboundMessage]:
        lane = self._lane(chat_id)
        deferred: list[InboundMessage] = []
        current = merged
        while True:
            integrity_box: list[TurnIntegrityState] = []
            deliver_task = asyncio.create_task(
                self._deliver(current, integrity_box),
                name=f"hearth-nb-deliver-{chat_id}",
            )
            await asyncio.sleep(0)
            get_task = asyncio.create_task(lane.queue.get())
            try:
                while True:
                    lane.integrity = integrity_box[0] if integrity_box else None
                    done, _pending = await asyncio.wait(
                        {deliver_task, get_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if deliver_task in done:
                        deferred.extend(await self._settle_batchable(get_task))
                        lane.integrity = None
                        deliver_task.result()
                        return deferred
                    assert get_task in done
                    item = get_task.result()
                    lane.integrity = integrity_box[0] if integrity_box else None
                    get_task = asyncio.create_task(lane.queue.get())
                    assert isinstance(item, InboundMessage)
                    if not is_batchable_inbound(item, self._gate):
                        deliver_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await deliver_task
                        lane.integrity = None
                        await self._deliver(item, None)
                        deferred.extend(await self._settle_batchable(get_task))
                        return deferred
                    if turn_blocks_interrupt(lane.integrity, self._gate, chat_id):
                        deferred.append(item)
                        continue
                    extras = await self._drain_batchable(lane, seed=[item])
                    deliver_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await deliver_task
                    extras.extend(await self._settle_batchable(get_task))
                    current = merge_inbound_messages([current, *extras])
                    lane.integrity = None
                    break
                if deliver_task.done():
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    lane.integrity = None
                    if deliver_task.cancelled():
                        continue
                    deliver_task.result()
                    return deferred
                continue
            except asyncio.CancelledError:
                deliver_task.cancel()
                get_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await deliver_task
                    await get_task
                raise

    async def _settle_batchable(self, task: asyncio.Task[InboundMessage]) -> list[InboundMessage]:
        """Rescue a completed get(); deliver non-batchable messages directly."""
        out: list[InboundMessage] = []
        for item in await _settle_get(task):
            if is_batchable_inbound(item, self._gate):
                out.append(item)
            else:
                await self._deliver(item, None)
        return out

    async def _drain_batchable(
        self,
        lane: _ChatLane,
        *,
        seed: list[InboundMessage],
    ) -> list[InboundMessage]:
        out = list(seed)
        while not lane.queue.empty():
            item = lane.queue.get_nowait()
            assert isinstance(item, InboundMessage)
            if not is_batchable_inbound(item, self._gate):
                await self._deliver(item, None)
                continue
            out.append(item)
        return out


async def serve_inbound_batched(
    consume_inbound: Callable[[], Awaitable[InboundMessage]],
    coordinator: ChatTurnCoordinator,
) -> None:
    while True:
        message = await consume_inbound()
        await coordinator.submit(message)

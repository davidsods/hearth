"""HEA-333: HEA-328 follow-ups for Telegram prefetch eligibility.

* Metadata stripping: a ``prefetch_eligible`` key is never trusted; eligibility is bound to the
  exact InboundMessage the Telegram text adapter published.
* Intended false negatives: batches, bold text, groups and protected content stay ineligible.
* iMessage and other non-Telegram channels stay ineligible until they add their own allowlist.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from nanobot.bus.events import InboundMessage
from telegram import MessageEntity

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.channels import telegram
from hearth_nb.app import chat as _app_chat
from hearth_nb.app import load_settings
from hearth_nb.channels.telegram_batching import (
    ChatTurnCoordinator,
    merge_inbound_messages,
    telegram_prefetch_eligible,
)
from test_hea328_browser_prefetch import (  # noqa: F401  (fixtures)
    _GROUP,
    _OWNER,
    _ROUND_TRIP_PROMPT,
    _URL,
    _entity,
    _message,
    telegram_turn,
    turn_calls,
)
from test_hea328_browser_prefetch import TurnCalls

@pytest.fixture(autouse=True)
def _read_only_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the read-only browser; HEA-416 turned the rest on by default."""
    for name in ("ACTIONS", "QWEN_ENTRY", "SITE_LINKS"):
        monkeypatch.setenv(f"HEARTH_NB_BROWSER_{name}_ENABLED", "0")



def _inbound(channel: str, metadata: dict[str, Any], content: str = _ROUND_TRIP_PROMPT) -> InboundMessage:
    return InboundMessage(channel=channel, sender_id="42", chat_id="42", content=content, metadata=metadata)


async def _accept(channel, **fields: Any) -> InboundMessage:
    message = _message(**fields)
    await telegram.accept_telegram_update(
        channel, SimpleNamespace(message=message, effective_user=message.from_user)
    )
    # Fail immediately if the adapter dropped the update instead of hanging on an empty queue.
    await asyncio.sleep(0)
    assert not channel.bus.inbound.empty(), "Telegram adapter did not publish the update"
    return channel.bus.inbound.get_nowait()


def _adapter_inbound(telegram_turn, **fields: Any) -> InboundMessage:
    return asyncio.run(_accept(telegram_turn[0], **fields))


def _deliver(telegram_turn, inbound: InboundMessage) -> None:
    asyncio.run(telegram_turn[1](inbound))


# --- Item 3: metadata stripping -------------------------------------------------


SPOOFED = [True, "true", 1, "True", object()]


@pytest.mark.parametrize("spoof", SPOOFED, ids=["true", "str", "int", "True-str", "other-object"])
def test_direct_bus_caller_cannot_spoof_prefetch_eligibility(turn_calls: TurnCalls, telegram_turn, spoof) -> None:
    _deliver(telegram_turn, _inbound("telegram", {"user_id": 42, "prefetch_eligible": spoof}))
    assert turn_calls.events == ["model"]


@pytest.mark.parametrize("channel_name", ["imessage", "cli", "web"])
def test_non_telegram_channel_metadata_cannot_spoof_prefetch_eligibility(
    turn_calls: TurnCalls, telegram_turn, channel_name
) -> None:
    _deliver(telegram_turn, _inbound(channel_name, {"user_id": 42, "prefetch_eligible": True}))
    assert turn_calls.events == ["model"]


def test_handle_message_strips_caller_supplied_prefetch_eligibility(telegram_turn) -> None:
    channel, _deliver_turn = telegram_turn
    spoofed = {"user_id": 42, "prefetch_eligible": True}

    async def run() -> InboundMessage:
        assert await channel._handle_message(sender_id="42", chat_id="42", content=_ROUND_TRIP_PROMPT, metadata=spoofed)
        return await asyncio.wait_for(channel.bus.consume_inbound(), 5)

    inbound = asyncio.run(run())
    assert "prefetch_eligible" not in inbound.metadata
    assert not telegram_prefetch_eligible(inbound)
    assert spoofed["prefetch_eligible"] is True  # the caller's own dict is not mutated


def test_merge_strips_spoofed_prefetch_eligibility() -> None:
    merged = merge_inbound_messages([_inbound("telegram", {"prefetch_eligible": True})])
    assert "prefetch_eligible" not in merged.metadata
    assert not telegram_prefetch_eligible(merged)


def test_adapter_message_is_eligible_and_carries_no_metadata_key(turn_calls: TurnCalls, telegram_turn) -> None:
    inbound = _adapter_inbound(telegram_turn)
    assert "prefetch_eligible" not in inbound.metadata
    assert telegram_prefetch_eligible(inbound)
    merged = merge_inbound_messages([inbound])
    assert telegram_prefetch_eligible(merged)
    _deliver(telegram_turn, merged)
    assert turn_calls.events == [f"browser_open {_URL}", "model"]


async def _until(predicate, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for the turn")
        await asyncio.sleep(0.01)


async def _stop(task: asyncio.Task) -> None:
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


async def _accept_without_consuming(channel, **fields: Any) -> None:
    message = _message(**fields)
    await telegram.accept_telegram_update(
        channel, SimpleNamespace(message=message, effective_user=message.from_user)
    )


@pytest.mark.parametrize("batching", ["0", "1"], ids=["batching-off", "batching-on"])
def test_adapter_prefetch_through_bus_consumer(
    turn_calls: TurnCalls, telegram_turn, monkeypatch: pytest.MonkeyPatch, batching: str
) -> None:
    """An eligible adapter update prefetches through the real bus consumer in both batching modes."""
    channel = telegram_turn[0]
    monkeypatch.setenv("HEARTH_NB_MESSAGE_BATCHING_ENABLED", batching)
    settings = load_settings()
    delivered: list[InboundMessage] = []
    original_deliver = telegram.deliver_turn

    async def recording_deliver(ch, st, tk, message, **kwargs):
        delivered.append(message)
        return await original_deliver(ch, st, tk, message, **kwargs)

    monkeypatch.setattr(telegram, "deliver_turn", recording_deliver)

    async def run() -> None:
        # Production selector picks the consumer from HEARTH_NB_MESSAGE_BATCHING_ENABLED.
        task = telegram.start_inbound_worker(
            channel, settings, "123:fixture", telegram.approval_gate_for(settings)
        )
        try:
            await _accept_without_consuming(channel)
            await _until(lambda: "model" in turn_calls.events)
        finally:
            await _stop(task)

    asyncio.run(run())
    assert turn_calls.events == [f"browser_open {_URL}", "model"]
    assert len(delivered) == 1
    # Only the batched coordinator merges, which stamps ``telegram_batched`` on the delivered message.
    assert ("telegram_batched" in (delivered[0].metadata or {})) is (batching == "1")
    if batching == "1":
        assert delivered[0].metadata["telegram_batched"] is False


def test_copied_metadata_cannot_authorize_a_new_message(turn_calls: TurnCalls, telegram_turn) -> None:
    eligible = _adapter_inbound(telegram_turn)
    assert telegram_prefetch_eligible(eligible)
    copied = _inbound("telegram", dict(eligible.metadata))
    assert not telegram_prefetch_eligible(copied)
    assert not telegram_prefetch_eligible(merge_inbound_messages([copied]))
    _deliver(telegram_turn, copied)
    assert turn_calls.events == ["model"]


def test_changed_text_on_eligible_message_loses_eligibility(turn_calls: TurnCalls, telegram_turn) -> None:
    inbound = _adapter_inbound(telegram_turn)
    inbound.content = f"Use your browser to open {_URL} and tell me the page title"
    assert not telegram_prefetch_eligible(inbound)
    assert not telegram_prefetch_eligible(merge_inbound_messages([inbound]))
    _deliver(telegram_turn, inbound)
    assert turn_calls.events == ["model"]


def test_grant_does_not_leak_to_later_messages(telegram_turn) -> None:
    channel, _deliver_turn = telegram_turn

    async def run() -> tuple[InboundMessage, InboundMessage]:
        eligible = await _accept(channel)
        assert await channel._handle_message(sender_id="42", chat_id="42", content=_ROUND_TRIP_PROMPT, metadata={})
        return eligible, await asyncio.wait_for(channel.bus.consume_inbound(), 5)

    eligible, later = asyncio.run(run())
    assert telegram_prefetch_eligible(eligible)
    assert not telegram_prefetch_eligible(later)


# --- Item 1: intended false negatives under the strict Telegram allowlist ---------


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"entities": _entity(MessageEntity.BOLD)}, id="bold"),
        pytest.param({"entities": _entity(MessageEntity.ITALIC)}, id="italic"),
        pytest.param({"chat": _GROUP}, id="group"),
        pytest.param({"has_protected_content": True}, id="protected-content"),
    ],
)
def test_intended_false_negatives_stay_ineligible(turn_calls: TurnCalls, telegram_turn, fields) -> None:
    inbound = _adapter_inbound(telegram_turn, **fields)
    assert not telegram_prefetch_eligible(inbound)
    _deliver(telegram_turn, inbound)
    assert "browser_open" in turn_calls.offered_tools
    assert turn_calls.events == ["model"]


def test_intended_false_negative_batch_stays_ineligible(turn_calls: TurnCalls, telegram_turn) -> None:
    """One valid browser request split across two messages: only eligibility can block it."""
    channel = telegram_turn[0]

    async def run() -> list[InboundMessage]:
        return [
            await _accept(channel, message_id=1, text="Use your browser to open"),
            await _accept(channel, message_id=2, text=_URL),
        ]

    first, second = asyncio.run(run())
    assert telegram_prefetch_eligible(first)
    merged = merge_inbound_messages([first, second])
    assert not telegram_prefetch_eligible(merged)
    _deliver(telegram_turn, merged)
    assert turn_calls.events == ["model"]


def test_interrupt_remerge_never_prefetches(
    turn_calls: TurnCalls, telegram_turn, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A follow-up arriving while the first turn is at the model re-merges it; no prefetch."""
    from hearth_nb.app import HearthOllamaProvider

    channel = telegram_turn[0]
    delivered: list[InboundMessage] = []

    async def run() -> None:
        at_model = asyncio.Event()
        release = asyncio.Event()
        original = HearthOllamaProvider.chat

        async def gated(self, messages, tools=None, **kwargs):
            if not at_model.is_set():
                at_model.set()
                await release.wait()
            return await original(self, messages, tools=tools, **kwargs)

        monkeypatch.setattr(HearthOllamaProvider, "chat", gated)
        monkeypatch.setattr(HearthOllamaProvider, "chat_stream", gated)
        first = await _accept(channel, message_id=1, text="Use your browser to open")
        follow = await _accept(channel, message_id=2, text=_URL)
        settings = load_settings()

        async def deliver_batch(message: InboundMessage, integrity_out: list | None) -> None:
            delivered.append(message)
            await telegram.deliver_turn(
                channel, settings, "123:fixture", message, integrity_out=integrity_out
            )

        coordinator = ChatTurnCoordinator(
            ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db")), deliver=deliver_batch, window_ms=5
        )
        await coordinator.submit(first)
        await asyncio.wait_for(at_model.wait(), 10)
        await coordinator.submit(follow)
        await asyncio.sleep(0.05)
        release.set()
        await _until(lambda: len(delivered) >= 2 and "model" in turn_calls.events)
        await asyncio.sleep(0.1)

    asyncio.run(run())
    assert delivered[-1].content == f"Use your browser to open\n{_URL}"
    assert not telegram_prefetch_eligible(delivered[-1])
    assert f"browser_open {_URL}" not in turn_calls.events
    assert "model" in turn_calls.events


# --- Item 2: iMessage and other channels stay ineligible --------------------------


def test_imessage_stays_ineligible_until_it_opts_in(turn_calls: TurnCalls) -> None:
    """The non-Telegram turn entry point (chat) never prefetches unless a channel opts in."""
    asyncio.run(_app_chat(_ROUND_TRIP_PROMPT, trace_channel="imessage"))
    assert "browser_open" in turn_calls.offered_tools
    assert turn_calls.events == ["model"]


def test_imessage_channel_label_through_telegram_delivery_stays_ineligible(turn_calls: TurnCalls, telegram_turn) -> None:
    eligible = _adapter_inbound(telegram_turn)
    assert telegram_prefetch_eligible(eligible)
    imessage = InboundMessage(
        channel="imessage",
        sender_id=eligible.sender_id,
        chat_id=eligible.chat_id,
        content=eligible.content,
        metadata=dict(eligible.metadata),
    )
    assert not telegram_prefetch_eligible(imessage)
    _deliver(telegram_turn, imessage)
    assert turn_calls.events == ["model"]


def test_eligible_telegram_message_relabelled_as_imessage_stays_ineligible(
    turn_calls: TurnCalls, telegram_turn
) -> None:
    eligible = _adapter_inbound(telegram_turn)
    eligible.channel = "imessage"
    assert not telegram_prefetch_eligible(eligible)
    _deliver(telegram_turn, eligible)
    assert turn_calls.events == ["model"]

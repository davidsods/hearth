"""HEA-333: HEA-328 follow-ups for Telegram prefetch eligibility.

* Metadata stripping: a ``prefetch_eligible`` key not set by the Telegram text adapter is dropped.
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

from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_batching import (
    TELEGRAM_PREFETCH_MARK,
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
from test_hea328_browser_prefetch import TurnCalls  # noqa: E402


def _inbound(channel: str, metadata: dict[str, Any]) -> InboundMessage:
    return InboundMessage(
        channel=channel, sender_id="42", chat_id="42", content=_ROUND_TRIP_PROMPT, metadata=metadata
    )


def _adapter_inbound(telegram_turn, **fields: Any) -> InboundMessage:
    channel, _deliver = telegram_turn
    message = _message(**fields)

    async def run() -> InboundMessage:
        await telegram.accept_telegram_update(
            channel, SimpleNamespace(message=message, effective_user=message.from_user)
        )
        return await channel.bus.consume_inbound()

    return asyncio.run(run())


def _deliver(telegram_turn, inbound: InboundMessage) -> None:
    channel, deliver = telegram_turn
    asyncio.run(deliver(inbound))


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
        return await channel.bus.consume_inbound()

    inbound = asyncio.run(run())
    assert "prefetch_eligible" not in inbound.metadata
    assert spoofed["prefetch_eligible"] is True  # the caller's own dict is not mutated


def test_merge_strips_spoofed_prefetch_eligibility() -> None:
    merged = merge_inbound_messages([_inbound("telegram", {"prefetch_eligible": True})])
    assert "prefetch_eligible" not in merged.metadata
    assert not telegram_prefetch_eligible(merged.metadata)


def test_adapter_mark_is_trusted_and_survives_single_merge(turn_calls: TurnCalls, telegram_turn) -> None:
    inbound = _adapter_inbound(telegram_turn)
    assert inbound.metadata["prefetch_eligible"] is TELEGRAM_PREFETCH_MARK
    merged = merge_inbound_messages([inbound])
    assert telegram_prefetch_eligible(merged.metadata)
    _deliver(telegram_turn, merged)
    assert turn_calls.events == [f"browser_open {_URL}", "model"]


def test_eligibility_check_rejects_plain_true() -> None:
    assert not telegram_prefetch_eligible({"prefetch_eligible": True})
    assert telegram_prefetch_eligible({"prefetch_eligible": TELEGRAM_PREFETCH_MARK})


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
    assert "prefetch_eligible" not in inbound.metadata
    _deliver(telegram_turn, inbound)
    assert "browser_open" in turn_calls.offered_tools
    assert turn_calls.events == ["model"]


def test_intended_false_negative_batch_stays_ineligible(turn_calls: TurnCalls, telegram_turn) -> None:
    first = _adapter_inbound(telegram_turn, message_id=1)
    second = _adapter_inbound(telegram_turn, message_id=2)
    assert first.metadata["prefetch_eligible"] is TELEGRAM_PREFETCH_MARK
    merged = merge_inbound_messages([first, second])
    assert "prefetch_eligible" not in merged.metadata
    _deliver(telegram_turn, merged)
    assert turn_calls.events == ["model"]


# --- Item 2: iMessage and other channels stay ineligible --------------------------


def test_imessage_stays_ineligible_until_it_opts_in(turn_calls: TurnCalls, telegram_turn) -> None:
    inbound = _adapter_inbound(telegram_turn)
    assert telegram_prefetch_eligible(inbound.metadata)
    imessage = InboundMessage(
        channel="imessage",
        sender_id=inbound.sender_id,
        chat_id=inbound.chat_id,
        content=inbound.content,
        metadata=dict(inbound.metadata),
    )
    _deliver(telegram_turn, imessage)
    assert turn_calls.events == ["model"]

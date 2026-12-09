"""HEA-55: per-chat Telegram batching and mid-turn interrupt (hermetic)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.channels.telegram_batching import (
    ChatTurnCoordinator,
    is_batchable_inbound,
    message_batching_enabled,
)
from hearth_nb.integrity_hook import TurnIntegrityState
from nanobot.bus.events import InboundMessage


def _msg(chat_id: str, text: str) -> InboundMessage:
    return InboundMessage(
        channel="telegram", sender_id=chat_id, chat_id=chat_id, content=text
    )


def test_flag_default_on_env_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_MESSAGE_BATCHING_ENABLED", raising=False)
    assert message_batching_enabled() is True
    monkeypatch.setenv("HEARTH_NB_MESSAGE_BATCHING_ENABLED", "0")
    assert message_batching_enabled() is False
    monkeypatch.setenv("HEARTH_NB_MESSAGE_BATCHING_ENABLED", "false")
    assert message_batching_enabled() is False
    monkeypatch.setenv("HEARTH_NB_MESSAGE_BATCHING_ENABLED", "1")
    assert message_batching_enabled() is True


def test_two_quick_messages_one_turn() -> None:
    out: list[str] = []

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        del ib
        out.append(m.content)

    async def run() -> None:
        c = ChatTurnCoordinator(ApprovalGate(PendingApprovalStore()), deliver=deliver, window_ms=80)
        await c.submit(_msg("1", "hello"))
        await asyncio.sleep(0.01)
        await c.submit(_msg("1", "world"))
        await asyncio.sleep(0.12)

    asyncio.run(run())
    assert out == ["hello\nworld"]


def test_message_after_window_is_new_turn() -> None:
    out: list[str] = []

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        del ib
        out.append(m.content)

    async def run() -> None:
        c = ChatTurnCoordinator(ApprovalGate(PendingApprovalStore()), deliver=deliver, window_ms=40)
        await c.submit(_msg("1", "first"))
        await asyncio.sleep(0.08)
        await c.submit(_msg("1", "second"))
        await asyncio.sleep(0.08)

    asyncio.run(run())
    assert out == ["first", "second"]


def test_mid_turn_interrupt_before_side_effects() -> None:
    out: list[str] = []
    cancelled = False

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        del ib
        out.append(m.content)
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            nonlocal cancelled
            cancelled = True
            raise

    async def run() -> None:
        c = ChatTurnCoordinator(ApprovalGate(PendingApprovalStore()), deliver=deliver, window_ms=5)
        await c.submit(_msg("1", "hello"))
        await asyncio.sleep(0.02)
        await c.submit(_msg("1", "wait, world"))
        await asyncio.sleep(0.35)

    asyncio.run(run())
    assert cancelled and out[-1] == "hello\nwait, world"


def test_no_interrupt_after_side_effect() -> None:
    out: list[str] = []

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        if ib is not None:
            ib.clear()
            st = TurnIntegrityState(user_text=m.content)
            st.tool_results.append(ToolResultRecord("save_preference", "ok", "ok"))
            ib.append(st)
        out.append(m.content)
        await asyncio.sleep(0.15)

    async def run() -> None:
        c = ChatTurnCoordinator(ApprovalGate(PendingApprovalStore()), deliver=deliver, window_ms=5)
        await c.submit(_msg("1", "save my pref"))
        await asyncio.sleep(0.05)
        await c.submit(_msg("1", "extra line"))
        await asyncio.sleep(0.25)

    asyncio.run(run())
    assert out == ["save my pref", "extra line"]


def test_approval_replies_not_batched(tmp_path: Path) -> None:
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "a.db"))
    gate.request(CHAT_A := "1", action_type="send_email", impact=ImpactTag.OUTBOUND, summary="x", payload={})
    assert is_batchable_inbound(_msg(CHAT_A, "yes"), gate) is False
    out: list[str] = []

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        del ib
        out.append(m.content)

    async def run() -> None:
        c = ChatTurnCoordinator(gate, deliver=deliver, window_ms=200)
        await c.submit(_msg(CHAT_A, "yes"))
        await asyncio.sleep(0.06)

    asyncio.run(run())
    assert out == ["yes"]


def test_per_chat_isolation() -> None:
    out: list[tuple[str, str]] = []

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        del ib
        out.append((str(m.chat_id), m.content))

    async def run() -> None:
        c = ChatTurnCoordinator(ApprovalGate(PendingApprovalStore()), deliver=deliver, window_ms=60)
        for cid, parts in (("a", ("a1", "a2")), ("b", ("b1", "b2"))):
            await c.submit(_msg(cid, parts[0]))
        await asyncio.sleep(0.01)
        for cid, parts in (("a", ("a1", "a2")), ("b", ("b1", "b2"))):
            await c.submit(_msg(cid, parts[1]))
        await asyncio.sleep(0.1)

    asyncio.run(run())
    assert ("a", "a1\na2") in out and ("b", "b1\nb2") in out and len(out) == 2

def test_message_arriving_as_turn_finishes_is_not_dropped() -> None:
    """Next message lands in the same loop tick the turn completes (HEA-55 live RT)."""
    out: list[str] = []
    holder: dict[str, ChatTurnCoordinator] = {}

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        del ib
        out.append(m.content)
        if m.content == "first":
            await holder["c"].submit(_msg("1", "second"))

    async def run() -> None:
        c = ChatTurnCoordinator(ApprovalGate(PendingApprovalStore()), deliver=deliver, window_ms=5)
        holder["c"] = c
        await c.submit(_msg("1", "first"))
        await asyncio.sleep(0.2)

    asyncio.run(run())
    assert out == ["first", "second"]


def test_non_batchable_message_rescued_at_turn_end_is_delivered_directly(
    tmp_path: Path,
) -> None:
    """Approval reply landing as the turn finishes must bypass the debounce path."""
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "a.db"))
    out: list[tuple[str, bool]] = []
    holder: dict[str, ChatTurnCoordinator] = {}

    async def deliver(m: InboundMessage, ib: list | None) -> None:
        out.append((m.content, ib is None))
        if m.content == "first":
            gate.request("1", action_type="send_email", impact=ImpactTag.OUTBOUND, summary="x", payload={})
            await holder["c"].submit(_msg("1", "yes"))

    async def run() -> None:
        c = ChatTurnCoordinator(gate, deliver=deliver, window_ms=5)
        holder["c"] = c
        await c.submit(_msg("1", "first"))
        await asyncio.sleep(0.2)

    asyncio.run(run())
    # "yes" delivered directly (ib None) not via the batched path.
    assert out == [("first", False), ("yes", True)]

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


def test_message_arriving_as_delivery_finishes_is_preserved() -> None:
    async def run() -> None:
        delivered: asyncio.Queue[str] = asyncio.Queue()
        gate = ApprovalGate(PendingApprovalStore())

        async def deliver(m: InboundMessage, ib: list | None) -> None:
            if m.content == "first":
                # Wake up the inbound waiter on the same loop iteration as
                # delivery completion, as a fast reply to the outbound turn can do.
                await coordinator.submit(_msg("1", "second"))
            delivered.put_nowait(m.content)

        coordinator = ChatTurnCoordinator(gate, deliver=deliver, window_ms=0)
        await coordinator.submit(_msg("1", "first"))
        assert await asyncio.wait_for(delivered.get(), 1) == "first"
        assert await asyncio.wait_for(delivered.get(), 1) == "second"

    asyncio.run(run())


def test_early_denial_waits_for_approval_prompt() -> None:
    async def run() -> None:
        gate = ApprovalGate(PendingApprovalStore())
        pending = asyncio.Event()
        finish_prompt = asyncio.Event()
        delivered: asyncio.Queue[str] = asyncio.Queue()

        async def deliver(m: InboundMessage, ib: list | None) -> None:
            if m.content == "draft":
                gate.request(
                    "1",
                    action_type="send_email",
                    impact=ImpactTag.OUTBOUND,
                    summary="Draft a message",
                    payload={},
                )
                pending.set()
                await finish_prompt.wait()
                delivered.put_nowait("approval prompt")
            else:
                assert ib is None
                decision = gate.handle_user_reply("1", m.content)
                assert decision is not None
                delivered.put_nowait(decision)

        coordinator = ChatTurnCoordinator(gate, deliver=deliver, window_ms=0)
        await coordinator.submit(_msg("1", "draft"))
        await asyncio.wait_for(pending.wait(), 1)
        await coordinator.submit(_msg("1", "no"))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(delivered.get(), 0.01)
        finish_prompt.set()
        assert await asyncio.wait_for(delivered.get(), 1) == "approval prompt"
        assert "Cancelled" in await asyncio.wait_for(delivered.get(), 1)
        assert not gate.has_pending("1")

    asyncio.run(run())


def test_callback_keeps_its_position_between_batched_messages() -> None:
    async def run() -> None:
        delivered: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()

        async def deliver(m: InboundMessage, ib: list | None) -> None:
            delivered.put_nowait((m.content, ib is not None))

        coordinator = ChatTurnCoordinator(
            ApprovalGate(PendingApprovalStore()), deliver=deliver, window_ms=5
        )
        callback = _msg("1", "button")
        callback.metadata["is_callback"] = True
        for message in (_msg("1", "first"), callback, _msg("1", "last")):
            await coordinator.submit(message)
        for expected in (("first", True), ("button", False), ("last", True)):
            assert await asyncio.wait_for(delivered.get(), 1) == expected

    asyncio.run(run())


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

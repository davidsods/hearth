"""HEA-103: Telegram inline confirm buttons (shared approval path)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hearth_nb.apple_reminders import (
    FakeAppleRemindersBackend,
    set_apple_reminders_backend_for_tests,
)
from hearth_nb.apple_reminders_turn import register_apple_reminders_gate_executor
from hearth_nb.approvals import ApprovalGate, ImpactTag, pending_confirm_delivered
from hearth_nb.approvals_store import ApprovalsStore, ApprovalStatus
from hearth_nb.channels import telegram as tg_mod
from hearth_nb.channels.telegram_confirm import (
    LEGACY_CALLBACK_ANSWER,
    approval_button_rows,
    nb_confirm_buttons_enabled,
    parse_approval_callback_data,
)
from hearth_nb.shortcut_reply import (
    mark_confirm_delivered_after_send,
    outbound_reply_shows_pending_confirm,
)
from nanobot.bus.events import InboundMessage, OutboundMessage

from test_nb_telegram_channel import (  # noqa: PLC2701
    ALLOWED,
    TOKEN,
    _Obj,
    _home_with_token,
    _settings,
    build_telegram_channel,
)


def test_parse_approval_callback_data_bound_id() -> None:
    parsed = parse_approval_callback_data("yes:abcdefghijklmnopqrstuvwxyz12")
    assert parsed == (True, "abcdefghijklmnopqrstuvwxyz12")
    assert parse_approval_callback_data("no:abc") == (False, "abc")
    assert parse_approval_callback_data("yes") is None


def test_mark_delivered_requires_confirm_text_or_buttons(tmp_path: Path) -> None:
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "g.db"))
    gate.register_executor("send_email", lambda _p: "sent")
    gate.request(
        "c",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    pending = gate.get_pending("c")
    assert pending is not None
    mark_confirm_delivered_after_send(
        gate,
        "c",
        pending.action_id,
        sent_text="Email sent (stub).",
        buttons=[],
    )
    assert not pending_confirm_delivered(gate.get_pending("c") or pending)


def test_approval_reply_path_without_confirm_not_marked_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: pending-turn replies must not mark delivered without confirm copy."""
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    gate.register_executor("send_email", lambda _p: "Email sent (stub).")
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
        user_id="owner",
    )
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    mark_confirm_delivered_after_send(
        gate,
        str(ALLOWED),
        pending.action_id,
        user_id="owner",
        sent_text="Email sent (stub).",
        buttons=[],
    )
    assert not pending_confirm_delivered(gate.get_pending(str(ALLOWED)) or pending)


def test_callback_does_not_reach_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "1")
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    runs: list[str] = []
    gate.register_executor("send_email", lambda _p: runs.append("ran") or "Email sent (stub).")
    gate.request(
        str(ALLOWED),
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email",
        payload={},
        user_id="owner",
    )
    pending = gate.get_pending(str(ALLOWED))
    assert pending is not None
    prompt = str(pending.payload.get("confirm_prompt") or "")
    mark_confirm_delivered_after_send(gate, str(ALLOWED), pending.action_id, user_id="owner")
    gate.store_confirm_message_id(
        pending.action_id, chat_id=str(ALLOWED), message_id=42
    )

    published: list[InboundMessage] = []

    async def _spy_publish(msg: InboundMessage) -> None:
        published.append(msg)

    channel.bus.publish_inbound = _spy_publish  # type: ignore[method-assign]
    outbound: list[OutboundMessage] = []

    async def _send(msg: OutboundMessage) -> None:
        outbound.append(msg)

    channel.send = _send  # type: ignore[method-assign]

    class _Query:
        data = f"yes:{pending.action_id}"
        message = _Obj(chat_id=ALLOWED, message_id=42, chat=_Obj(type="private"))

        async def answer(self) -> None:
            return None

        async def edit_message_reply_markup(self, reply_markup: object = None) -> None:
            del reply_markup
            return None

    update = _Obj(callback_query=_Query(), effective_user=_Obj(id="owner"))

    async def _tap() -> None:
        await channel._on_callback_query(update, None)  # noqa: SLF001

    asyncio.run(_tap())
    assert published == []
    assert runs == ["ran"]
    assert outbound and "Email sent" in outbound[-1].content


def test_double_callback_runs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    backend = FakeAppleRemindersBackend()
    set_apple_reminders_backend_for_tests(backend)
    db = tmp_path / "r.db"
    gate = ApprovalGate(ApprovalsStore.open(db_path=db))
    register_apple_reminders_gate_executor(gate)
    gate.request(
        "chat",
        action_type="apple_reminders_add",
        impact=ImpactTag.DESTRUCTIVE,
        summary="Add 'Call mom' to Hearth Test",
        payload={"title": "Call mom", "list_name": "Hearth Test"},
        user_id="u1",
    )
    pending = gate.get_pending("chat")
    assert pending is not None
    mark_confirm_delivered_after_send(gate, "chat", pending.action_id, user_id="u1")
    gate.store_confirm_message_id(pending.action_id, chat_id="chat", message_id=7)
    first = gate.handle_approval_callback(
        chat_id="chat",
        user_id="u1",
        approved=True,
        approval_id=pending.action_id,
        message_id=7,
    )
    second = gate.handle_approval_callback(
        chat_id="chat",
        user_id="u1",
        approved=True,
        approval_id=pending.action_id,
        message_id=7,
    )
    assert "Call mom" in first or "reminder" in first.lower()
    assert len(backend.writes) == 1
    assert first == second or "reminder" in second.lower()


def test_callback_wrong_user_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    set_apple_reminders_backend_for_tests(FakeAppleRemindersBackend())
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "w.db"))
    register_apple_reminders_gate_executor(gate)
    gate.request(
        "chat",
        action_type="apple_reminders_add",
        impact=ImpactTag.DESTRUCTIVE,
        summary="Add 'Call mom'",
        payload={"title": "Call mom"},
        user_id="owner",
    )
    pending = gate.get_pending("chat")
    assert pending is not None
    mark_confirm_delivered_after_send(gate, "chat", pending.action_id, user_id="owner")
    gate.store_confirm_message_id(pending.action_id, chat_id="chat", message_id=3)
    reply = gate.handle_approval_callback(
        chat_id="chat",
        user_id="intruder",
        approved=True,
        approval_id=pending.action_id,
        message_id=3,
    )
    assert "does not match" in reply
    assert gate.has_pending("chat")


def test_callback_expired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    set_apple_reminders_backend_for_tests(FakeAppleRemindersBackend())
    store = ApprovalsStore.open(db_path=tmp_path / "e.db")
    gate = ApprovalGate(store)
    register_apple_reminders_gate_executor(gate)
    gate.request(
        "chat",
        action_type="apple_reminders_add",
        impact=ImpactTag.DESTRUCTIVE,
        summary="Add 'Call mom'",
        payload={"title": "Call mom"},
        user_id="u1",
    )
    pending = gate.get_pending("chat")
    assert pending is not None
    row = store.get_by_id(pending.action_id)
    assert row is not None
    expired = (datetime.now(timezone.utc) - timedelta(seconds=10)).replace(microsecond=0)
    store.update_extra(
        pending.action_id,
        {**row.extra, "confirm_delivered_at": expired.isoformat(), "confirm_shown": True},
    )
    store._conn.execute(  # noqa: SLF001
        "UPDATE approvals SET expires_at=? WHERE id=?",
        (expired.isoformat(), pending.action_id),
    )
    store._conn.commit()  # noqa: SLF001
    reply = gate.handle_approval_callback(
        chat_id="chat",
        user_id="u1",
        approved=True,
        approval_id=pending.action_id,
        message_id=1,
    )
    assert "expired" in reply.lower()


def test_restart_survives_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    backend = FakeAppleRemindersBackend()
    set_apple_reminders_backend_for_tests(backend)
    db = tmp_path / "persist.db"
    gate1 = ApprovalGate(ApprovalsStore.open(db_path=db))
    register_apple_reminders_gate_executor(gate1)
    gate1.request(
        "chat",
        action_type="apple_reminders_add",
        impact=ImpactTag.DESTRUCTIVE,
        summary="Add 'Ping'",
        payload={"title": "Ping"},
        user_id="u1",
    )
    pending = gate1.get_pending("chat")
    assert pending is not None
    mark_confirm_delivered_after_send(gate1, "chat", pending.action_id, user_id="u1")
    gate1.store_confirm_message_id(pending.action_id, chat_id="chat", message_id=9)
    gate2 = ApprovalGate(ApprovalsStore.open(db_path=db))
    register_apple_reminders_gate_executor(gate2)
    gate2.handle_approval_callback(
        chat_id="chat",
        user_id="u1",
        approved=True,
        approval_id=pending.action_id,
        message_id=9,
    )
    assert len(backend.writes) == 1


def test_text_yes_id_requires_delivered_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    set_apple_reminders_backend_for_tests(FakeAppleRemindersBackend())
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "t.db"))
    register_apple_reminders_gate_executor(gate)
    gate.request(
        "chat",
        action_type="apple_reminders_add",
        impact=ImpactTag.DESTRUCTIVE,
        summary="Add 'Call mom'",
        payload={"title": "Call mom"},
        user_id="u1",
    )
    pending = gate.get_pending("chat")
    assert pending is not None
    blocked = gate.handle_user_reply("chat", f"yes:{pending.action_id}", user_id="u1")
    assert blocked is not None
    assert "Call mom" in blocked
    mark_confirm_delivered_after_send(gate, "chat", pending.action_id, user_id="u1")
    ran = gate.handle_user_reply("chat", f"yes:{pending.action_id}", user_id="u1")
    assert ran is not None
    assert "expired" not in ran.lower() or "reminder" in ran.lower()


def test_confirm_buttons_flag_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", raising=False)
    assert not nb_confirm_buttons_enabled()


def test_boilerplate_only_send_does_not_mark_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "1")
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "b.db"))
    gate.register_executor("send_email", lambda _p: "sent")
    gate.request(
        "c",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    pending = gate.get_pending("c")
    assert pending is not None
    stored = str(pending.payload.get("confirm_prompt") or "")
    assert stored
    boilerplate = (
        "I need your approval before I do this (outbound):\nSend email to Ada\n\n"
        "Reply **yes** to proceed, or **no** to cancel."
    )
    assert boilerplate not in stored or stored not in boilerplate
    mark_confirm_delivered_after_send(
        gate,
        "c",
        pending.action_id,
        sent_text=boilerplate,
        buttons=[],
    )
    assert not outbound_reply_shows_pending_confirm(gate, "c", boilerplate)
    assert not pending_confirm_delivered(gate.get_pending("c") or pending)
    blocked = gate.handle_user_reply("c", f"yes:{pending.action_id}")
    assert blocked is not None
    assert gate.get_pending("c") is not None


def test_stored_confirm_prompt_marks_delivered(tmp_path: Path) -> None:
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "s.db"))
    gate.register_executor("send_email", lambda _p: "sent")
    gate.request(
        "c",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    pending = gate.get_pending("c")
    assert pending is not None
    stored = str(pending.payload.get("confirm_prompt") or "")
    mark_confirm_delivered_after_send(
        gate,
        "c",
        pending.action_id,
        sent_text=stored,
        buttons=[],
    )
    assert pending_confirm_delivered(gate.get_pending("c") or pending)


def test_bound_buttons_mark_delivered(tmp_path: Path) -> None:
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "btn.db"))
    gate.register_executor("send_email", lambda _p: "sent")
    gate.request(
        "c",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={},
    )
    pending = gate.get_pending("c")
    assert pending is not None
    mark_confirm_delivered_after_send(
        gate,
        "c",
        pending.action_id,
        sent_text="",
        buttons=approval_button_rows(pending.action_id),
    )
    assert pending_confirm_delivered(gate.get_pending("c") or pending)


@pytest.mark.parametrize("callback_data", ["yes", "no", "not-a-callback"])
def test_legacy_callback_never_reaches_bus_or_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    callback_data: str,
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, TOKEN)
    gate = tg_mod.approval_gate_for(settings)
    claims: list[object] = []
    original_claim = gate.handle_approval_callback

    def _spy_claim(**kwargs: object) -> str:
        claims.append(kwargs)
        return original_claim(**kwargs)

    gate.handle_approval_callback = _spy_claim  # type: ignore[method-assign]
    published: list[InboundMessage] = []
    answers: list[str | None] = []

    async def _spy_publish(msg: InboundMessage) -> None:
        published.append(msg)

    channel.bus.publish_inbound = _spy_publish  # type: ignore[method-assign]

    class _Query:
        def __init__(self) -> None:
            self.data = callback_data
            self.message = _Obj(chat_id=ALLOWED, message_id=1, chat=_Obj(type="private"))

        async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
            del show_alert
            answers.append(text)

    update = _Obj(callback_query=_Query(), effective_user=_Obj(id=ALLOWED))

    async def _tap() -> None:
        await channel._on_callback_query(update, None)  # noqa: SLF001

    asyncio.run(_tap())
    assert published == []
    assert claims == []
    assert answers == [LEGACY_CALLBACK_ANSWER]
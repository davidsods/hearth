"""Smoke paths for M3 tools and approval gates."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.approvals import ApprovalGate, ImpactTag, register_default_executors
from hearth_daemon.memory import MemoryStore
from hearth_daemon.tools.email_adapter import email_stub_log, reset_email_stub_log
from hearth_daemon.tools.calendar_adapter import calendar_stub_log, reset_calendar_stub_log


@pytest.fixture(autouse=True)
def _clear_logs() -> None:
    reset_email_stub_log()
    reset_calendar_stub_log()
    yield


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    store = MemoryStore(tmp_path / "hearth.db")
    gate = ApprovalGate(store)
    register_default_executors(gate)
    return gate


def test_email_send_requires_yes(gate: ApprovalGate) -> None:
    chat = "1"
    gate.request(
        chat,
        action_type="email_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send email",
        payload={"to": "a@b.com", "subject": "Hi", "body": "Body"},
    )
    assert email_stub_log() == []
    gate.handle_user_reply(chat, "yes")
    assert email_stub_log() == [
        {"to": "a@b.com", "subject": "Hi", "body": "Body"},
    ]


def test_calendar_create_with_attendees_gated(gate: ApprovalGate) -> None:
    chat = "2"
    gate.request(
        chat,
        action_type="calendar_create",
        impact=ImpactTag.OUTBOUND,
        summary="Create with invite",
        payload={
            "title": "Sync",
            "start_iso": "2026-01-01T10:00:00",
            "end_iso": "2026-01-01T11:00:00",
            "attendees": ["friend@example.com"],
        },
    )
    assert calendar_stub_log() == []
    gate.handle_user_reply(chat, "yes")
    assert len(calendar_stub_log()) == 1
    assert calendar_stub_log()[0]["title"] == "Sync"


@pytest.mark.asyncio
async def test_add_reminder_persists_without_approval(tmp_path: Path) -> None:
    from hearth_daemon.reminders.parse_time import naive_today_at_hour
    from hearth_daemon.reminders.store import SQLiteReminderStore
    from hearth_daemon.tools.reminders_adapter import create_reminder_record, default_backend

    store = SQLiteReminderStore(tmp_path / "hearth.db")
    due = naive_today_at_hour(17, tz_name="UTC")
    _r, msg = await create_reminder_record(
        store,
        default_backend(),
        chat_id="1",
        source_message_id="src-1",
        text="Pick up package",
        due=due,
        tz_name="UTC",
    )
    assert "Reminder set" in msg
    assert len(store.list_for_chat("1")) == 1
    store.close()
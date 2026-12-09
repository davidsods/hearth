"""HEA-188: reminder lifecycle and delivery through the nb Telegram entry."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hearth_nb.acceptance.suite import AcceptanceSession
from hearth_nb.app import chat, load_settings
from hearth_nb.reminders.runtime import (
    ReminderService,
    nb_reminders_enabled,
    reset_reminder_service_for_tests,
)
from hearth_nb.tools.reminders import reminder_tools
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_DUE = "2026-12-07T17:00:00+00:00"


@pytest.fixture(autouse=True)
def _reset_reminders() -> None:
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


def test_reminders_default_off_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_REMINDERS_ENABLED", raising=False)
    assert nb_reminders_enabled() is False


def test_no_source_message_id_leak_in_chat_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        (tmp_path / "home").mkdir()
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
        monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
        monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
        from hearth_nb.app import load_settings

        due = _DUE
        server.state.set_chat_script(
            ChatScript(
                replies=[
                    {
                        "tool_calls": [
                            {
                                "id": "call_add",
                                "type": "function",
                                "function": {
                                    "name": "add_reminder",
                                    "arguments": {"title": "dentist", "due_iso": due},
                                },
                            }
                        ]
                    }
                ]
            )
        )
        server.state.push_chat_script(
            ChatScript(replies=[{"content": "Reminder set for tomorrow: dentist."}])
        )
        settings = load_settings()
        reply = asyncio.run(
            chat(
                "Remind me tomorrow at 9 to see the dentist",
                settings=settings,
                chat_id="leak-test",
            )
        )
        assert "source message id" not in reply.lower()
        from hearth_nb.store.db import resolve_hearth_db_path

        path = resolve_hearth_db_path(settings.data_dir)
        assert path.is_file()
    finally:
        server.stop()


def test_telegram_lifecycle_add_update_complete_cancel(tmp_path: Path) -> None:
    asyncio.run(_test_telegram_lifecycle_add_update_complete_cancel(tmp_path))


@pytest.mark.parametrize(
    ("title", "command", "decision", "status"),
    [
        ("call mom", "cancel the reminder to call mom", "yes", "canceled"),
        ("call the dentist", "cancel the dentist reminder", "no", "pending"),
    ],
)
def test_named_cancellation_traces_approval_before_changing_reminder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    title: str,
    command: str,
    decision: str,
    status: str,
) -> None:
    from hearth_nb import tracing
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from hearth_nb.reminders.runtime import ParsedDue, get_reminder_service
    from hearth_nb.turn.handlers.agent_loop import AgentLoopHandler
    from hearth_nb.turn.protocol import HandlerResult

    async def reply_without_tool(*_args: object) -> HandlerResult:
        return HandlerResult(reply="Please confirm whether to cancel the reminder.")

    monkeypatch.setattr(AgentLoopHandler, "handle", reply_without_tool)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    settings = load_settings()
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    service = get_reminder_service(settings)
    assert service is not None

    async def exercise() -> None:
        due = ParsedDue(datetime.now(timezone.utc) + timedelta(days=1), "tomorrow")
        reminder, _ = await service.create(
            chat_id="ap", source_message_id="create", text=title, due=due, tz="UTC"
        )
        other, _ = await service.create(
            chat_id="other", source_message_id="other-create", text=title, due=due, tz="UTC"
        )
        prompt = await chat(command, settings=settings, approval_gate=gate, chat_id="ap")
        assert "I need your approval" in prompt
        assert title in prompt
        pending = gate.get_pending("ap")
        assert pending is not None
        assert pending.payload["reminder_id"] == reminder.id
        assert service.store.get(reminder.id).status == "pending"

        runtime = tracing.get_tracing(settings)
        assert runtime is not None
        trace = runtime.store.recent_turns(1)[0]
        assert trace["tools_invoked"] == ["cancel_reminder"]
        assert any(
            span["kind"] == "tool" and span["attrs"].get("status") == "approval_required"
            for span in runtime.store.spans_for(trace["trace_id"])
        )

        reply = await chat(decision, settings=settings, approval_gate=gate, chat_id="ap")
        if decision == "yes":
            assert reply == f"Canceled reminder: {title}."
        else:
            assert reply.startswith("Cancelled. I did **not** run:")
        assert service.store.get(reminder.id).status == status
        assert service.store.get(other.id).status == "pending"
        assert not gate.has_pending("ap")

    asyncio.run(exercise())


async def _test_telegram_lifecycle_add_update_complete_cancel(tmp_path: Path) -> None:
    work = tmp_path / "life"
    session = AcceptanceSession(
        work,
        flag="HEARTH_NB_REMINDERS_ENABLED",
        flag_on=True,
        model="llama3.2",
        real=False,
    )
    try:
        session.script(
            [
                {"tool": "add_reminder", "arguments": {"title": "call mom", "due_iso": _DUE}},
                {"content": "Reminder set for tomorrow: call mom."},
            ]
        )
        add_reply = await session.say("Remind me tomorrow at 9 to call mom")
        assert "source message id" not in add_reply.lower()
        rows = session.reminder_rows()
        assert any(r.get("status") == "pending" and "mom" in str(r.get("text")) for r in rows)

        session.script(
            [
                {
                    "tool": "update_reminder",
                    "arguments": {
                        "text_match": "mom",
                        "new_title": "call mom and dad",
                        "due_iso": _DUE,
                    },
                },
                {"content": "Updated reminder: call mom and dad."},
            ]
        )
        await session.say("Change the mom reminder to call mom and dad")
        rows = session.reminder_rows()
        assert any(r.get("status") == "pending" and "dad" in str(r.get("text")) for r in rows)

        session.script(
            [
                {"tool": "complete_reminder", "arguments": {"text_match": "dad"}},
                {"content": "Completed reminder: call mom and dad."},
            ]
        )
        await session.say("Mark the mom and dad reminder complete")
        rows = session.reminder_rows()
        assert not any(r.get("status") == "pending" for r in rows)
        assert any(r.get("status") == "completed" for r in rows)

        session.script(
            [
                {"tool": "add_reminder", "arguments": {"title": "dentist", "due_iso": _DUE}},
                {"content": "Reminder set: dentist."},
            ]
        )
        await session.say("Remind me tomorrow at 5 about the dentist")
        session.script(
            [
                {"tool": "cancel_reminder", "arguments": {"text_match": "dentist"}},
                {"content": "I can cancel the dentist reminder. Reply yes to proceed."},
            ]
        )
        pending_reply = await session.say("Cancel the dentist reminder")
        assert "yes" in pending_reply.lower()
        rows = session.reminder_rows()
        assert any(r.get("status") == "pending" and "dentist" in str(r.get("text")) for r in rows)
        cancel_reply = await session.say("yes")
        assert "source message id" not in cancel_reply.lower()
        assert "cancel" in cancel_reply.lower()
        rows = session.reminder_rows()
        assert any(r.get("status") == "canceled" and "dentist" in str(r.get("text")) for r in rows)
    finally:
        session.close()


def test_cancel_no_match_stays_pending(tmp_path: Path) -> None:
    asyncio.run(_test_cancel_no_match_stays_pending(tmp_path))


async def _test_cancel_no_match_stays_pending(tmp_path: Path) -> None:
    session = AcceptanceSession(
        tmp_path / "nomatch",
        flag="HEARTH_NB_REMINDERS_ENABLED",
        flag_on=True,
        model="llama3.2",
        real=False,
    )
    try:
        session.script(
            [
                {"tool": "add_reminder", "arguments": {"title": "stretch", "due_iso": _DUE}},
                {"content": "Reminder set: stretch."},
            ]
        )
        await session.say("Remind me at 5 to stretch")
        session.script([{"content": "Reminder cancelled."}])
        reply = await session.say("Cancel it")
        rows = session.reminder_rows()
        assert any(r.get("status") == "pending" and "stretch" in str(r.get("text")) for r in rows)
        assert "cancel" in reply.lower() or "didn't" in reply.lower() or "did not" in reply.lower()
    finally:
        session.close()


def test_cancel_tool_prompts_for_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(_test_cancel_tool_prompts_for_approval(tmp_path, monkeypatch))


async def _test_cancel_tool_prompts_for_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from hearth_nb.tools.registry import build_routed_tool_registry
    from hearth_nb.intent_router import classify_turn_intent, build_turn_route

    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    user = "Cancel the dentist reminder"
    registry = build_routed_tool_registry(
        reminder_tools(),
        user_text=user,
        route=build_turn_route(user, classify_turn_intent(user)),
        gate=gate,
        chat_id="ap",
    )
    tool = registry.get("cancel_reminder")
    assert tool is not None
    out = await tool.execute(text_match="dentist")
    assert "approval" in str(getattr(out, "content", out)).lower()


def test_fires_once_via_telegram_deliver_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_fires_once_via_telegram_deliver_hook(tmp_path, monkeypatch))


async def _fires_once_via_telegram_deliver_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    clock = {"t": base}
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setattr(time, "time", lambda: clock["t"].timestamp())
    import nanobot.cron.service as cron_mod

    monkeypatch.setattr(cron_mod, "_now_ms", lambda: int(clock["t"].timestamp() * 1000))
    sent: list[str] = []

    async def deliver(_c: str, body: str) -> None:
        sent.append(body)

    svc = ReminderService(
        tmp_path,
        deliver=deliver,
        now_ms=lambda: int(clock["t"].timestamp() * 1000),
    )
    await svc.start()
    due = base + timedelta(seconds=90)
    from hearth_nb.reminders.runtime import ParsedDue

    parsed = ParsedDue(due_at_utc=due, display_local="soon")
    await svc.create(chat_id="9", source_message_id="s1", text="ping", due=parsed, tz="UTC")
    await svc.stop()

    svc2 = ReminderService(
        tmp_path, deliver=deliver, now_ms=lambda: int(clock["t"].timestamp() * 1000)
    )
    await svc2.start()
    clock["t"] = due
    jobs = [j for j in svc2._cron.list_jobs(include_disabled=True) if j.id.startswith("hearth-rem-")]
    assert jobs
    await svc2._cron.run_job(jobs[0].id, force=True)
    assert len(sent) == 1
    await svc2._cron.run_job(jobs[0].id, force=True)
    assert len(sent) == 1
    await svc2.stop()


def test_no_delivery_after_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_no_delivery_after_cancel(tmp_path, monkeypatch))


async def _no_delivery_after_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc)
    clock = {"t": base}
    monkeypatch.setattr(time, "time", lambda: clock["t"].timestamp())
    import nanobot.cron.service as cron_mod

    monkeypatch.setattr(cron_mod, "_now_ms", lambda: int(clock["t"].timestamp() * 1000))
    sent: list[str] = []

    async def deliver(_c: str, body: str) -> None:
        sent.append(body)

    svc = ReminderService(tmp_path, deliver=deliver, now_ms=lambda: int(clock["t"].timestamp() * 1000))
    await svc.start()
    due = base + timedelta(minutes=1)
    from hearth_nb.reminders.runtime import ParsedDue

    parsed = ParsedDue(due_at_utc=due, display_local="x")
    await svc.create(chat_id="1", source_message_id="x", text="gone", due=parsed, tz="UTC")
    row = svc.store.find_match("1", "gone")
    assert row is not None
    svc.unschedule(row.id)
    svc.store.set_status(row.id, "canceled")
    clock["t"] = due
    for j in svc._cron.list_jobs(include_disabled=True):
        await svc._cron.run_job(j.id, force=True)
    assert sent == []
    await svc.stop()


def test_flag_off_refuses_add_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    add = next(t for t in reminder_tools() if t.name == "add_reminder")
    out = asyncio.run(add.execute(title="x", due_iso=_DUE))
    assert "disabled" in str(out).lower()
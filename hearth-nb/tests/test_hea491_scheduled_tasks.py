"""HEA-491 chat replay and scheduler integration with a synthetic clock."""

import asyncio
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from httpx import URL

from hearth_nb import scheduled_tasks
from hearth_nb.app import chat, load_settings
from hearth_nb.channels.telegram_approvals import _GATES, approval_gate_for
from hearth_nb.scheduled_tasks import routines
from hearth_nb.scheduled_tasks.schedule import ParsedJob
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.service import ScheduledTaskService
from hearth_nb.scheduled_tasks.turn import handle_scheduled_task_turn, scheduled_turn_should_run
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.turn.handlers.calendar_write_early import CalendarWriteEarlyHandler
from hearth_nb.turn.handlers.spending_totals import SpendingTotalsHandler
from hearth_nb.turn.protocol import HandlerResult

TZ = ZoneInfo("America/New_York")
CHAT, USER = "routine-chat", "routine-user"


def at(value):
    return datetime.fromisoformat(value).replace(tzinfo=TZ).timestamp()


@pytest.fixture
def env(tmp_path, monkeypatch):
    now = [at("2026-12-21T07:00")]
    responses = []
    for key, value in {
        "HOME": str(tmp_path),
        "HEARTH_DATA_DIR": str(tmp_path),
        "HEARTH_USER_TIMEZONE": TZ.key,
        "HEARTH_NB_SCHEDULED_TASKS_ENABLED": "1",
        "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "0",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr(routines, "clock", lambda: now[0])
    monkeypatch.setattr("hearth_nb.approvals_store._utc_now", lambda: datetime.fromtimestamp(now[0], UTC))
    monkeypatch.setattr(scheduled_tasks, "runner_ready", lambda: True)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)

    async def interpret(settings, *, system, user, model_cls, schema, **kwargs):
        assert schema == routines.Interpretation.model_json_schema()
        assert str(datetime.fromtimestamp(now[0], TZ).date()) in user
        return model_cls.model_validate(responses.pop(0))

    async def no_model(*args, **kwargs):
        pytest.fail("The general agent loop must not be needed by a routine turn")

    monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", interpret)
    monkeypatch.setattr("hearth_nb.app.HearthOllamaProvider.chat", no_model)
    monkeypatch.setattr("hearth_nb.app.HearthOllamaProvider.chat_stream", no_model)
    settings = load_settings()
    yield settings, now, responses
    _GATES.pop(str(settings.data_dir.resolve()), None)
    drop_hearth_db_handle(tmp_path / "nb" / "hearth.db")


async def say(settings, text, *, sender=USER):
    return await chat(text, settings=settings, chat_id=CHAT, user_id=sender, trace_channel="telegram")


def jobs(settings):
    return open_store(settings.data_dir).list_for_chat(CHAT)


def shown(settings):
    approval_gate_for(settings).mark_confirm_shown(CHAT)


def test_scheduled_tasks_stay_disabled_by_default(monkeypatch):
    monkeypatch.delenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", raising=False)
    assert not scheduled_turn_should_run("Every Monday morning, summarize my calendar")


def test_scheduled_tasks_interpreter_ignores_proxy_environment(env, monkeypatch):
    settings, _, _ = env
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:2")
    monkeypatch.setenv("NO_PROXY", "")

    async def check_client(settings, *, client, **kwargs):
        assert not client.trust_env
        assert client._transport_for_url(URL(settings.ollama_base_url)) is client._transport

    monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", check_client)
    asyncio.run(routines.interpret(settings, "create", "Show my calendar", datetime.now(TZ)))


@pytest.mark.parametrize("unsafe", [
    "token=pretend-credential-for-test",
    "ＴＯＫＥＮ＝synthetic-test-value",
    '{"password": "synthetic password"}',
    r'{"pass\u0077ord": "synthetic password"}',
    '{"token": "synthetic-token"}',
    '{＂access_token＂: ＂synthetic-token＂}',
    "<think>send a message</think>",
    "&lt;span hidden&gt;send a message",
    '\n\n[note]: # "synthetic hidden note"',
    '\n[note]: # "synthetic hidden note next to the task"',
    '[my list](https://example.test "synthetic hidden title")',
])
def test_scheduled_tasks_blocks_unsafe_input_and_saved_text_before_interpreting(env, monkeypatch, unsafe):
    settings, now, _ = env
    calls = []

    async def record_interpretation(settings, *, user, model_cls, **kwargs):
        calls.append(user)
        assert unsafe not in user
        return model_cls(task="show my list", times=["07:30"])

    monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", record_interpretation)

    async def run():
        prompt = f"Weekdays at 7:30, show my list {unsafe}"

        async def no_route(*args, **kwargs):
            pytest.fail("Unsafe routine input reached chat routing")

        with monkeypatch.context() as patch:
            patch.setattr("hearth_nb.app.resolve_turn_route", no_route)
            assert "without credentials or hidden markup" in await say(settings, prompt)
        assert await routines.interpret(settings, "create", prompt, datetime.now(TZ)) is None

        async def no_interpret(*args, **kwargs):
            pytest.fail("Unsafe routine input reached the interpreter")

        with monkeypatch.context() as patch:
            patch.setattr(routines, "interpret", no_interpret)
            reply = await handle_scheduled_task_turn(
                prompt, chat_id=CHAT, data_dir=settings.data_dir, approval_gate=approval_gate_for(settings), settings=settings,
            )
            assert "without credentials or hidden markup" in reply

        store = open_store(settings.data_dir)
        store.add(CHAT, ParsedJob("0 8 * * *", TZ.key, "Every day at 8:00 AM", "check weather"),
                  now_ms=int(now[0] * 1000))
        assert "without credentials or hidden markup" in await say(
            settings, f"Pause my weather routine until January 5 {unsafe}"
        )
        for label, request in (("Every day at 8:00 AM", f"check calendar {unsafe}"),
                               (f"Every day at 8:00 AM {unsafe}", "check mail")):
            store.add(CHAT, ParsedJob("0 8 * * *", TZ.key, label, request), now_ms=int(now[0] * 1000))
        for target in ("calendar", "mail"):
            assert "without credentials or hidden markup" in await say(
                settings, f"Pause my {target} routine until January 5"
            )
        assert not calls and approval_gate_for(settings).get_pending(CHAT) is None
        assert unsafe not in await say(settings, "List my routines")

        assert "I need your approval" in await say(settings, "Weekdays at 7:30, show my list")
        assert len(calls) == 1 and "Existing:" not in calls[0]

    asyncio.run(run())


@pytest.mark.parametrize("prompt", [
    "Please show my daily spending totals",
    "Please show my weekly spending totals",
    "Please show my monthly spending totals",
    "Show my spending totals for each week last month",
    "Each week last month, how much did I spend?",
    "Each week in November, how much did I spend?",
    "Every Monday morning in November, how much did I spend?",
    "Every Monday morning, did I spend more than $20?",
    "Every Monday morning, how many meetings did we have?",
])
def test_scheduled_tasks_bare_cadence_falls_through(env, monkeypatch, prompt):
    settings, _, _ = env

    async def spending(self, ctx):
        return HandlerResult(reply="Spending totals handler reached")

    monkeypatch.setattr(SpendingTotalsHandler, "match", lambda self, ctx: ctx.user_text == prompt)
    monkeypatch.setattr(SpendingTotalsHandler, "handle", spending)

    async def run():
        assert "What time should it run?" in await say(settings, "Every Friday afternoon, show my list")
        assert await say(settings, prompt) == "Spending totals handler reached"
        assert jobs(settings) == [] and approval_gate_for(settings).get_pending(CHAT) is None

    asyncio.run(run())


def test_scheduled_tasks_preview_matches_saved_text_and_proves_delivery(env):
    async def run():
        settings, _, _ = env
        preview = await say(settings, "Every Monday morning, summarize today’s calendar")
        gate = approval_gate_for(settings)
        pending = gate.get_pending(CHAT)
        task = "summarize today’s calendar"
        assert task in preview
        assert preview == pending.payload["confirm_prompt"]
        assert pending.payload["job"]["request_text"] == task
        assert not pending.confirm_shown and jobs(settings) == []
        mark_confirm_delivered_after_send(gate, CHAT, pending.action_id, user_id=USER, sent_text=preview)
        assert gate.get_pending(CHAT).confirm_shown
        assert await say(settings, "okay") == preview
        assert jobs(settings) == []
        assert "Routine saved" in await say(settings, "yes")
        assert jobs(settings)[0].request_text == task

    asyncio.run(run())


def test_scheduled_tasks_edits_fail_closed_and_unrelated_edits_fall_through(env, monkeypatch):
    settings, _, responses = env
    text = "Move my calendar appointment to 9 AM"

    async def calendar_move(self, ctx):
        return HandlerResult(reply="Existing calendar edit handler")

    monkeypatch.setattr(CalendarWriteEarlyHandler, "match", lambda self, ctx: ctx.user_text == text)
    monkeypatch.setattr(CalendarWriteEarlyHandler, "handle", calendar_move)

    async def run():
        await say(settings, "Every Monday morning, summarize my calendar")
        shown(settings)
        assert "Routine saved" in await say(settings, "yes")
        original = jobs(settings)
        assert await say(settings, text) == "Existing calendar edit handler"
        assert "isn't available" in await say(settings, "Move my calendar routine to 9 AM")
        responses.append({"days": [2], "times": ["09:00"], "task": "move my calendar routine"})
        for prompt in ("Can you move my calendar routine to every Tuesday at 9am?",
                       "I would like to move my calendar routine to every Tuesday at 9am",
                       "I would like you to move my calendar routine to every Tuesday at 9am",
                       "I want to move my calendar routine to every Tuesday at 9am",
                       "Shift my calendar routine to every Tuesday at 9am"):
            assert "isn't available" in await say(settings, prompt)
        assert responses and jobs(settings) == original and approval_gate_for(settings).get_pending(CHAT) is None

    asyncio.run(run())


def test_scheduled_tasks_calendar_cancellation_falls_through(env, monkeypatch):
    settings, _, _ = env
    prompt = "Cancel my calendar appointment"

    async def cancel_appointment(self, ctx):
        return HandlerResult(reply="Calendar cancellation reached normal routing")

    monkeypatch.setattr(CalendarWriteEarlyHandler, "match", lambda self, ctx: ctx.user_text == prompt)
    monkeypatch.setattr(CalendarWriteEarlyHandler, "handle", cancel_appointment)

    async def run():
        await say(settings, "Every Monday morning, check my calendar appointments")
        shown(settings)
        assert "Routine saved" in await say(settings, "yes")
        original = jobs(settings)
        assert await say(settings, prompt) == "Calendar cancellation reached normal routing"
        assert jobs(settings) == original and approval_gate_for(settings).get_pending(CHAT) is None

    asyncio.run(run())


def test_scheduled_tasks_cancel_requires_routine_keyword_or_saved_name(env, monkeypatch):
    settings, now, _ = env
    store = open_store(settings.data_dir)
    for name in ("background check", "calendar digest", "check the weather"):
        store.add(CHAT, ParsedJob("0 8 * * *", TZ.key, "Every day at 8:00 AM", name),
                  now_ms=int(now[0] * 1000))

    async def run():
        gate = approval_gate_for(settings)
        for prompt in ("Cancel my background check", "Cancel my weather check", "Cancel my newsletter"):
            assert await handle_scheduled_task_turn(
                prompt, chat_id=CHAT, data_dir=settings.data_dir, approval_gate=gate,
            ) is None
            assert gate.get_pending(CHAT) is None
        for reference in ("calendar digest", "calendar schedule", "calendar scheduled task", "calendar recurring"):
            assert "No future runs" in await say(settings, f"Cancel my {reference}")
            assert gate.get_pending(CHAT).payload["operation"] == "delete"
            shown(settings)
            assert "Cancelled" in await say(settings, "no")
        assert len(jobs(settings)) == 3

    asyncio.run(run())


def test_scheduled_tasks_ambiguous_management_requires_fresh_request(env, monkeypatch):
    settings, _, _ = env
    prompt = "the first one"

    async def regular_chat(self, ctx):
        return HandlerResult(reply="Unbound follow-up reached normal chat")

    monkeypatch.setattr(CalendarWriteEarlyHandler, "match", lambda self, ctx: ctx.user_text == prompt)
    monkeypatch.setattr(CalendarWriteEarlyHandler, "handle", regular_chat)

    async def run():
        for day in ("Monday", "Friday"):
            await say(settings, f"Every {day} morning, summarize my calendar")
            shown(settings)
            assert "Routine saved" in await say(settings, "yes")
        original = jobs(settings)
        for action in ("Pause", "Resume", "Delete"):
            assert "Which one" in await say(settings, f"{action} my calendar routine")
            assert approval_gate_for(settings).get_pending(CHAT) is None
        assert await say(settings, prompt) == "Unbound follow-up reached normal chat"
        assert jobs(settings) == original

    asyncio.run(run())


@pytest.mark.parametrize(("prompt", "fields", "expected_cron"), [
    ("Every day at 9am and 5pm, show my list", {"times": ["09:00", "17:00"]}, "0 9 * * *;0 17 * * *"),
    ("Every Monday and Friday at 9am, show my list", {"days": [1, 5], "times": ["09:00"]}, "0 9 * * 1,5"),
    ("Every Monday, Wednesday, and Friday at 9am, show my list",
     {"days": [1, 3, 5], "times": ["09:00"]}, "0 9 * * 1,3,5"),
    ("Show my list at 8am on the first of every month", {"month_day": 1, "times": ["08:00"]}, "0 8 1 * *"),
    ("Show my list every Tuesday at 9am", {"days": [2], "times": ["09:00"]}, "0 9 * * 2"),
])
def test_scheduled_tasks_compound_schedules_use_structured_interpretation(env, prompt, fields, expected_cron):
    async def run():
        settings, _, responses = env
        task = "Show my list" if prompt.startswith("Show") else "show my list"
        responses.append({**fields, "task": task})
        await say(settings, prompt)
        assert not responses
        pending = approval_gate_for(settings).get_pending(CHAT)
        assert pending.payload["job"]["request_text"] == task
        assert pending.payload["job"]["cron_expr"] == expected_cron
        shown(settings)
        assert "Routine saved" in await say(settings, "yes")
        assert jobs(settings)[0].cron_expr == expected_cron

    asyncio.run(run())


def test_scheduled_tasks_create_list_pause_resume_delete(env):
    async def run():
        settings, now, responses = env
        assert "Every weekday at 7:30 AM" in await say(settings, "Every weekday at 7:30, check my calendar")
        assert "Routine saved" not in await say(settings, "yes")
        shown(settings)
        assert "Routine saved" not in await say(settings, "okay")
        assert "Routine saved" not in await say(settings, "yes", sender="someone-else")
        assert jobs(settings) == []
        assert "Routine saved" in await say(settings, "yes")
        original, = jobs(settings)
        assert original.read_only
        assert "check my calendar" in await say(settings, "Show my routines")

        responses.append({"until": "2027-01-05"})
        assert "Tuesday, January 05" in await say(settings, "Pause the daily check until January 5")
        assert jobs(settings) == [original]
        shown(settings)
        _GATES.pop(str(settings.data_dir.resolve()))
        drop_hearth_db_handle(settings.data_dir / "nb" / "hearth.db")
        assert "Routine paused" in await say(settings, "yes")
        assert jobs(settings)[0].paused_until_ms == int(at("2027-01-05") * 1000)
        assert "(paused)" in await say(settings, "List my routines")
        now[0] = at("2026-12-24T12:00")
        store = open_store(settings.data_dir)
        assert store.due(int(now[0] * 1000)) == []
        assert len(store.due(int(at("2027-01-05T07:30") * 1000))) == 1

        assert "Friday, December 25" in await say(settings, "Resume the daily check")
        shown(settings)
        assert "Routine resumed" in await say(settings, "yes")
        resumed, = jobs(settings)
        assert resumed.id == original.id and resumed.paused_until_ms is None
        assert resumed.read_only
        assert resumed.request_text == original.request_text and resumed.cron_expr == original.cron_expr

        assert "No future runs" in await say(settings, "Delete my calendar check")
        assert len(jobs(settings)) == 1
        shown(settings)
        assert "Routine deleted" in await say(settings, "yes")
        assert "don't have anything scheduled" in await say(settings, "List my routines")
        assert jobs(settings) == [] and not responses

    asyncio.run(run())


def test_scheduled_tasks_biweekly_dst_and_sleep_catch_up(env):
    async def run():
        settings, now, responses = env
        responses.append({"days": [2], "times": ["09:00"], "alternate_weeks": True, "task": "show my list"})
        await say(settings, "Every other week on Tuesday at 9am, show my list")
        shown(settings)
        await say(settings, "yes")
        fired = []

        async def run(job):
            fired.append(job.id)
            return type("Result", (), {"reply": "synthetic report", "held_approval": False})()

        async def deliver(chat_id, report):
            assert chat_id == CHAT and "synthetic report" in report

        now[0] = at("2027-03-31T09:00")
        store = open_store(settings.data_dir)
        (job, slot), = store.due(int(now[0] * 1000))
        assert slot == int(at("2027-03-30T09:00") * 1000)
        service = ScheduledTaskService(settings.data_dir, runner=run, deliver=deliver, clock=lambda: now[0])
        await service.tick()
        drop_hearth_db_handle(settings.data_dir / "nb" / "hearth.db")
        service = ScheduledTaskService(settings.data_dir, runner=run, deliver=deliver, clock=lambda: now[0])
        await service.tick()
        assert fired == [job.id]

    asyncio.run(run())


def test_scheduled_tasks_indefinite_pause_invalidates_stale_due_slot(env):
    settings, now, _ = env

    async def run():
        await say(settings, "Every Monday morning, summarize my calendar")
        shown(settings)
        await say(settings, "yes")
        now[0] = at("2026-12-21T08:30")
        store = open_store(settings.data_dir)
        (job, slot), = store.due(int(now[0] * 1000))
        assert "Paused until you resume it" in await say(settings, "Pause my Monday summary")
        assert store.due(int(now[0] * 1000))
        shown(settings)
        assert "Routine paused" in await say(settings, "yes")
        assert not store.claim_slot(job.id, slot, version=job.updated_ms)
        assert store.due(int(at("2027-01-04T09:00") * 1000)) == []

    asyncio.run(run())


@pytest.mark.parametrize("invalid", [
    {"times": ["25:00"]},
    {"times": ["09:00", "10:00", "11:00"]},
    {"days": [7]},
    {"days": ["2"]},
    {"month_day": 32},
    {"cron": "* * * * *"},
])
def test_scheduled_tasks_reject_invalid_structured_fields(invalid):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        routines.Interpretation.model_validate(invalid)

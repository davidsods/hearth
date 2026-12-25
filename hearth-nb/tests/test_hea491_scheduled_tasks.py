"""HEA-491 chat replay and scheduler integration with a synthetic clock."""

import asyncio
from dataclasses import replace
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
        assert schema == {**model_cls.model_json_schema(), "required": list(model_cls.model_fields)}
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


@pytest.mark.parametrize("action", ["create", "edit", "pause"])
def test_every_field_is_required_in_the_schema_sent_to_the_model(env, monkeypatch, action):
    """HEA-518: qwen4 leaves out optional fields, which dropped days, times and tasks."""
    sent = []

    async def record(settings, *, schema, **kwargs):
        sent.append(schema)

    monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", record)
    asyncio.run(routines.interpret(env[0], action, "Move my Monday summary to 9", datetime.now(TZ)))
    assert set(sent[0]["required"]) == set(sent[0]["properties"]) >= {"times", "days", "until"}


def test_an_edit_that_repeats_the_routine_name_keeps_its_task(env):
    now = datetime(2026, 12, 21, 7, tzinfo=TZ)
    text = "Change my mail check to Tuesdays"
    parsed = routines.compile_schedule(routines.Interpretation(task="summarize my unread mail", days=[1], times=["08:00"]), TZ.key)
    old = open_store(env[0].data_dir).add(CHAT, parsed, now_ms=int(now.timestamp() * 1000))
    new = routines.edit_job(old, routines.EditInterpretation(reference="my mail check", task="mail check", days=[2]), text, now)
    assert (new.request_text, new.cron_expr) == ("summarize my unread mail", "0 8 * * 2")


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


def test_hea513_time_only_edit_requires_yes_and_leaves_unrelated_edits_alone(env, monkeypatch):
    settings, now, responses = env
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
        prompt = "Move my Monday summary to 9"
        fields = {"reference": "my Monday summary", "times": ["09:00"]}
        responses.append(fields)
        preview = await say(settings, prompt)
        assert "I need your approval" in preview
        assert "Every Monday at 8:00 AM" in preview and "Every Monday at 9:00 AM" in preview
        assert jobs(settings) == original  # No answer.
        shown(settings)
        assert await say(settings, "okay") == preview
        assert jobs(settings) == original
        assert "Cancelled" in await say(settings, "no")
        assert jobs(settings) == original

        now[0] = at("2026-12-21T08:59:30")
        responses.append(fields)
        await say(settings, prompt)
        shown(settings)
        now[0] = at("2026-12-21T09:01")
        assert "Every Monday at 9:00 AM" in await say(settings, "yes")
        updated, = jobs(settings)
        assert updated.id == original[0].id and updated.cron_expr == "0 9 * * 1"
        assert updated.request_text == original[0].request_text
        assert open_store(settings.data_dir).due(int(now[0] * 1000)) == []
        assert not responses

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


def test_hea513_ambiguous_management_stops_after_one_unresolved_answer(env, monkeypatch):
    settings, _, _ = env
    prompt = "the calendar routine"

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
        assert "Which one" in await say(settings, "Pause my calendar routine")
        assert "couldn't tell which routine" in await say(settings, prompt)
        assert approval_gate_for(settings).get_pending(CHAT) is None
        assert await say(settings, prompt) == "Unbound follow-up reached normal chat"
        assert jobs(settings) == original

    asyncio.run(run())


@pytest.mark.parametrize(("cron", "schedule", "anchor"), [
    ("0 8 * * 1-5", "Every weekday at 8:00 AM", None),
    ("0 8 * * 1", "Every other week on Monday at 8:00 AM", int(at("2026-12-21T08:00") * 1000)),
])
def test_hea513_daily_edit_clears_weekday_mask_and_alternate_anchor(env, cron, schedule, anchor):
    settings, now, responses = env
    store = open_store(settings.data_dir)
    original = store.add(CHAT, ParsedJob(cron, TZ.key, schedule, "summarize my calendar"),
                         now_ms=int(now[0] * 1000), anchor_ms=anchor)

    async def run():
        responses.append({"reference": "my calendar summary", "days": [], "times": ["08:00"]})
        preview = await say(settings, "Make my calendar summary run every day at 8")
        assert "Every day at 8:00 AM" in preview
        assert store.get(original.id) == original
        shown(settings)
        assert "Every day at 8:00 AM" in await say(settings, "yes")
        updated, = jobs(settings)
        assert (updated.id, updated.cron_expr, updated.anchor_ms) == (original.id, "0 8 * * *", None)
        saturday = int(at("2026-12-26T08:01") * 1000)
        assert store.due(saturday) == [(updated, int(at("2026-12-26T08:00") * 1000))]

    asyncio.run(run())


def test_hea513_task_edit_preserves_schedule_pause_and_last_fired(env):
    settings, now, responses = env
    store = open_store(settings.data_dir)
    now_ms = int(now[0] * 1000)
    calendar = store.add(CHAT, ParsedJob("0 8 1 * *;0 17 1 * *", TZ.key,
                                        "Every month on day 1 at 8:00 AM and 5:00 PM", "check my calendar"),
                         now_ms=now_ms)
    now[0] = at("2027-01-01T08:05")
    fired_slot = int(at("2027-01-01T08:00") * 1000)
    assert store.claim_slot(calendar.id, fired_slot, version=calendar.updated_ms)

    async def run():
        await say(settings, "Pause my calendar routine")
        shown(settings)
        assert "Routine paused" in await say(settings, "yes")
        responses.append({"reference": "my calendar routine", "task": "show my reminders"})
        preview = await say(settings, "Change my calendar routine to show my reminders")
        assert "Paused until you resume it" in preview and "show my reminders" in preview
        shown(settings)
        assert "show my reminders" in await say(settings, "yes")
        updated, = jobs(settings)
        assert updated.id == calendar.id and updated.cron_expr == calendar.cron_expr
        assert updated.paused_until_ms == -1 and updated.last_fired_slot_ms == fired_slot
        assert updated.read_only

    asyncio.run(run())


def test_hea513_ambiguous_edit_keeps_original_candidates_and_edit(env):
    settings, now, responses = env
    store = open_store(settings.data_dir)
    for day, number in (("Monday", 1), ("Friday", 5), ("Tuesday", 2)):
        task = "summarize my calendar" if day != "Tuesday" else "check the weather"
        if day == "Monday":
            task += " and prepare the Tuesday agenda"
        store.add(CHAT, ParsedJob(f"0 8 * * {number}", TZ.key, f"Every {day} at 8:00 AM", task),
                  now_ms=int(now[0] * 1000))

    async def run():
        baseline = jobs(settings)
        prompt = "Make my calendar summary run every day at 8"
        fields = {"reference": "my calendar summary", "days": [], "times": ["08:00"]}
        responses.append(fields)
        options = await say(settings, prompt)
        assert "Which one" in options and "Every Monday" in options and "Every Friday" in options
        assert "Every Tuesday" not in options
        assert "couldn't tell which routine" in await say(settings, "the one that runs every Tuesday at 8")
        assert jobs(settings) == baseline and approval_gate_for(settings).get_pending(CHAT) is None
        responses.append(fields)
        assert "Which one" in await say(settings, prompt)
        preview = await say(settings, "the one that runs every Monday at 8")
        assert "Every Monday at 8:00 AM" in preview and "Every day at 8:00 AM" in preview and "Friday" not in preview
        assert jobs(settings) == baseline
        shown(settings)
        assert "Routine updated" in await say(settings, "yes")
        changed = [job for job in jobs(settings) if job not in baseline]
        assert len(changed) == 1 and changed[0].cron_expr == "0 8 * * *"
        assert changed[0].id == next(job.id for job in baseline if job.cron_expr == "0 8 * * 1")

    asyncio.run(run())


def test_hea513_management_choice_uses_day_number_and_daily_name(env):
    settings, now, _ = env
    store = open_store(settings.data_dir)
    monday = store.add(CHAT, ParsedJob("0 8 * * 1", TZ.key, "Every Monday at 8:00 AM", "check my list"),
                       now_ms=int(now[0] * 1000))
    daily = store.add(CHAT, ParsedJob("0 9 * * *", TZ.key, "Every day at 9:00 AM", "check my list"),
                      now_ms=int(now[0] * 1000) + 1)

    async def run():
        assert "Which one" in await say(settings, "Pause my list routine")
        assert "Every Monday" in await say(settings, "the Monday routine")
        shown(settings)
        assert "Routine paused" in await say(settings, "yes")
        assert store.get(monday.id).paused_until_ms == -1 and store.get(daily.id) == daily

        assert "1. Every Monday" in await say(settings, "Resume my list routine")
        assert "Every Monday" in await say(settings, "1")
        shown(settings)
        assert "Routine resumed" in await say(settings, "yes")

        assert "Which one" in await say(settings, "Delete my list routine")
        assert "Every day at 9:00 AM" in await say(settings, "the daily check")
        shown(settings)
        assert "Routine deleted" in await say(settings, "yes")
        assert [job.id for job in jobs(settings)] == [monday.id]

    asyncio.run(run())


@pytest.mark.parametrize(("reply", "expected_time"), [
    ("the one at 08:00", None),
    ("the one at 9 a.m.", "9:00 AM"),
    ("the one at 8 P.M.", "8:00 PM"),
    ("the one at 8", "8:00 PM"),
    ("20:00", "8:00 PM"),
])
def test_hea513_management_choice_distinguishes_clock_times(env, reply, expected_time):
    settings, now, _ = env
    store = open_store(settings.data_dir)
    candidates = {
        time: store.add(CHAT, ParsedJob(f"0 {hour} * * *", TZ.key, f"Every day at {time}", "check my list"),
                        now_ms=int(now[0] * 1000))
        for hour, time in [(20, "8:00 PM"), (9, "9:00 AM")]
    }

    async def run():
        options = await say(settings, "Pause my list routine")
        assert "Which one" in options and all(time in options for time in candidates)
        response = await say(settings, reply)
        assert all(store.get(job.id) == job for job in candidates.values())
        if expected_time is None:
            assert "couldn't tell which routine" in response
            assert approval_gate_for(settings).get_pending(CHAT) is None
            return

        assert "I need your approval" in response and expected_time in response
        shown(settings)
        assert "Routine paused" in await say(settings, "yes")
        for time, job in candidates.items():
            if time == expected_time:
                assert store.get(job.id).paused_until_ms == -1
            else:
                assert store.get(job.id) == job

    asyncio.run(run())


def test_hea513_unsafe_choice_and_edit_are_rejected_before_routing(env, monkeypatch):
    settings, now, responses = env
    store = open_store(settings.data_dir)
    for day, number in (("Monday", 1), ("Friday", 5)):
        store.add(CHAT, ParsedJob(f"0 8 * * {number}", TZ.key, f"Every {day} at 8:00 AM", "check my calendar"),
                  now_ms=int(now[0] * 1000))

    async def run():
        original = jobs(settings)
        assert "Which one" in await say(settings, "Pause my calendar routine")

        async def no_route(*args, **kwargs):
            pytest.fail("Unsafe input reached routing")

        with monkeypatch.context() as patch:
            patch.setattr("hearth_nb.app.resolve_turn_route", no_route)
            assert "without credentials or hidden markup" in await say(settings, "the Monday routine <!-- hidden -->")
            assert "without credentials or hidden markup" in await say(
                settings, 'Move my Monday summary to 9 {"token": "synthetic-token"}'
            )
        assert jobs(settings) == original and not responses and approval_gate_for(settings).get_pending(CHAT) is None

    asyncio.run(run())


def test_hea513_stale_edit_approval_cannot_overwrite_a_newer_change(env):
    settings, now, responses = env
    store = open_store(settings.data_dir)
    original = store.add(CHAT, ParsedJob("0 8 * * 1", TZ.key, "Every Monday at 8:00 AM", "check my calendar"),
                         now_ms=int(now[0] * 1000))

    async def run():
        responses.append({"reference": "my Monday routine", "times": ["09:00"]})
        assert "I need your approval" in await say(settings, "Move my Monday routine to 9")
        shown(settings)
        assert store.set_pause(replace(original, paused_until_ms=-1), now_ms=int(now[0] * 1000))
        current = store.get(original.id)
        assert "routine has changed" in await say(settings, "yes")
        assert store.get(original.id) == current

    asyncio.run(run())


@pytest.mark.parametrize(("changes", "expected_cron", "anchored"), [
    ({"days": [2, 4]}, "0 8 * * 2,4", False),
    ({"days": [2], "alternate_weeks": True}, "0 8 * * 2", True),
    ({"month_day": 3}, "0 8 3 * *", False),
])
def test_hea513_cadence_edit_keeps_the_existing_time(env, changes, expected_cron, anchored):
    settings, now, _ = env
    old = open_store(settings.data_dir).add(
        CHAT, ParsedJob("0 8 * * 1", TZ.key, "Every Monday at 8:00 AM", "check the weather"),
        now_ms=int(now[0] * 1000),
    )
    edit = routines.EditInterpretation(**changes)
    updated = routines.edit_job(old, edit, "synthetic schedule change", datetime.fromtimestamp(now[0], TZ))
    assert updated.cron_expr == expected_cron
    assert (updated.anchor_ms is not None) == anchored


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


def test_hea513_daily_cue_ignores_cadence_words_in_saved_task_text(env):
    settings, now, responses = env
    store = open_store(settings.data_dir)
    monday = store.add(
        CHAT, ParsedJob("0 20 * * 1", TZ.key, "Every Monday at 8:00 PM", "prepare the daily agenda"),
        now_ms=int(now[0] * 1000),
    )
    daily = store.add(
        CHAT, ParsedJob("0 9 * * *", TZ.key, "Every day at 9:00 AM", "check my list"),
        now_ms=int(now[0] * 1000) + 1,
    )

    async def run():
        assert "Which one" in await say(settings, "Pause my routine")
        preview = await say(settings, "the daily routine")
        assert "Every day at 9:00 AM" in preview
        assert "Monday" not in preview
        shown(settings)
        assert "Routine paused" in await say(settings, "yes")
        assert store.get(daily.id).paused_until_ms == -1
        assert store.get(monday.id).paused_until_ms != -1

    asyncio.run(run())


def test_hea513_group_edit_returns_private_chat_message_without_interpreting(env, monkeypatch):
    settings, now, _ = env
    group = "-100123"
    store = open_store(settings.data_dir)
    store.add(group, ParsedJob("0 8 * * 1", TZ.key, "Every Monday at 8:00 AM", "summarize my calendar"),
              now_ms=int(now[0] * 1000))

    async def boom(*args, **kwargs):
        pytest.fail("A group-chat edit must not reach the interpreter")

    monkeypatch.setattr(routines, "interpret", boom)

    async def run():
        reply = await chat(
            "Move my Monday summary to 9", settings=settings, chat_id=group, user_id=USER, trace_channel="telegram",
        )
        assert reply == "Manage routines in a private chat so only you receive the reports."

    asyncio.run(run())


def test_hea513_forwarded_ambiguous_request_does_not_start_disambiguation(env):
    from hearth_nb.scheduled_tasks import turn as routine_turn
    from hearth_nb.send_turn import media_caption_turn

    settings, now, _ = env
    store = open_store(settings.data_dir)
    store.add(CHAT, ParsedJob("0 8 * * 1", TZ.key, "Every Monday at 8:00 AM", "check my list"),
              now_ms=int(now[0] * 1000))
    store.add(CHAT, ParsedJob("0 9 * * *", TZ.key, "Every day at 9:00 AM", "check my list"),
              now_ms=int(now[0] * 1000) + 1)
    routine_turn._choices.clear()

    async def run():
        with media_caption_turn():
            reply = await handle_scheduled_task_turn(
                "Pause my list routine", chat_id=CHAT, data_dir=settings.data_dir,
                approval_gate=approval_gate_for(settings), user_id=USER, settings=settings,
                trace_channel="telegram",
            )
        assert reply is None
        assert routine_turn._choices == {}

    asyncio.run(run())


def test_hea513_forwarded_choice_reply_does_not_consume_pending_choice(env):
    from hearth_nb.scheduled_tasks import turn as routine_turn
    from hearth_nb.scheduled_tasks.turn import take_routine_choice
    from hearth_nb.send_turn import in_media_caption_turn, media_caption_turn

    settings, now, _ = env
    store = open_store(settings.data_dir)
    monday = store.add(CHAT, ParsedJob("0 8 * * 1", TZ.key, "Every Monday at 8:00 AM", "check my list"),
                       now_ms=int(now[0] * 1000))
    daily = store.add(CHAT, ParsedJob("0 9 * * *", TZ.key, "Every day at 9:00 AM", "check my list"),
                      now_ms=int(now[0] * 1000) + 1)

    async def run():
        assert "Which one" in await say(settings, "Pause my list routine")
        pending = dict(routine_turn._choices)
        assert pending
        with media_caption_turn():
            choice = None if in_media_caption_turn() else take_routine_choice(
                settings.data_dir, "telegram", CHAT, USER,
            )
            reply = await handle_scheduled_task_turn(
                "2", chat_id=CHAT, data_dir=settings.data_dir,
                approval_gate=approval_gate_for(settings), user_id=USER, settings=settings,
                trace_channel="telegram", choice=choice,
            )
        assert choice is None and reply is None
        assert routine_turn._choices == pending
        assert approval_gate_for(settings).get_pending(CHAT) is None
        preview = await say(settings, "2")
        assert "pause" in preview.lower()
        shown(settings)
        assert "Routine paused" in await say(settings, "yes")
        paused = [job for job in (store.get(monday.id), store.get(daily.id)) if job.paused_until_ms == -1]
        assert len(paused) == 1

    asyncio.run(run())


def test_hea513_forwarded_edit_does_not_call_interpreter(env, monkeypatch):
    from hearth_nb.send_turn import media_caption_turn

    settings, now, _ = env
    store = open_store(settings.data_dir)
    store.add(CHAT, ParsedJob("0 8 * * 1", TZ.key, "Every Monday at 8:00 AM", "summarize my calendar"),
              now_ms=int(now[0] * 1000))

    async def boom(*args, **kwargs):
        pytest.fail("A forwarded edit must not reach the interpreter")

    monkeypatch.setattr(routines, "interpret", boom)

    async def run():
        with media_caption_turn():
            reply = await handle_scheduled_task_turn(
                "Move my Monday summary to 9", chat_id=CHAT, data_dir=settings.data_dir,
                approval_gate=approval_gate_for(settings), user_id=USER, settings=settings,
                trace_channel="telegram",
            )
        assert reply is None

    asyncio.run(run())

"""HEA-56: user-taught routines (hermetic; no Ollama, no Telegram)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.app import HearthSettings, chat
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.lists.runtime import reset_lists_store_for_tests
from hearth_nb.reminders.runtime import Reminder, SQLiteReminderStore, default_user_timezone
from hearth_nb.skill_turn import SkillTurnSetup, apply_skill_turn_before_agent
from hearth_nb.skills import loader as skills_loader
from hearth_nb.skills import routines
from hearth_nb.skills.enable import make_skill_enable_executor
from hearth_nb.skills.registry import SkillStatus
from hearth_nb.skills.routines import Routines, RoutineSpec, routines_enabled
from hearth_nb.store.db import resolve_hearth_db_path
from approval_test_helpers import handle_user_reply_with_delivery

_CASES = json.loads((Path(__file__).parent / "fixtures" / "hea56-routines.json").read_text())["cases"]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    for name in ("SKILLS", "ROUTINES", "REMINDERS", "LISTS"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    skills_loader._RUNTIMES.clear()
    reset_lists_store_for_tests()
    yield
    reset_lists_store_for_tests()


def _gate(tmp_path: Path, routines: Routines) -> ApprovalGate:
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    gate.register_executor("skill_enable", make_skill_enable_executor(routines.skills))
    return gate


def _say(routines: Routines, gate: ApprovalGate, text: str, message_id: str = "1") -> str | None:
    if gate.has_pending("c"):
        return handle_user_reply_with_delivery(gate, "c", text)
    return routines.reply(text, chat_id="c", gate=gate, message_id=message_id)


@pytest.mark.parametrize("case", _CASES, ids=[c["id"] for c in _CASES])
def test_eval_cases_through_chat(case: dict, tmp_path: Path) -> None:
    """Real chat() entry point: no other early reply steals these phrasings."""
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:9",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )
    gate = _gate(tmp_path, Routines(settings.data_dir))

    for i, turn in enumerate(case["turns"]):
        reply = asyncio.run(
            chat(turn["say"], settings=settings, approval_gate=gate, chat_id="c", user_id="c", source_message_id=str(i))
        )
        assert turn["expect"] in reply, (turn["say"], reply)


def test_run_survives_restart_and_retry_does_not_duplicate(tmp_path: Path) -> None:
    first = Routines(tmp_path / "data")
    gate = _gate(tmp_path, first)
    _say(first, gate, "when I say gym, log it")
    assert first.reply("gym", chat_id="c", gate=gate, message_id="1") is None  # no yes yet
    _say(first, gate, "yes")
    skills_loader._RUNTIMES.clear()
    after = Routines(tmp_path / "data")
    assert _say(after, gate, "Gym!", "7") == _say(after, gate, "Gym!", "7")
    assert len(after._sql("SELECT * FROM list_items")) == 1
    assert len(after._sql("SELECT * FROM routine_runs WHERE ok=1")) == 1
    assert after.reply("gym", chat_id="other", gate=gate, message_id="8") is None


def test_stored_disallowed_tool_is_blocked_and_logged(tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    spec = RoutineSpec(chat_id="c", tool="send_outbound_message", phrase="ping")
    routines.propose(spec, "ping log", "test", _gate(tmp_path, routines))
    routines.skills.enable("ping-log")
    assert "blocked" in routines.reply("ping", chat_id="c", gate=None, message_id="1")
    assert routines._sql("SELECT ok FROM routine_runs")[0][0] == 0


def test_outside_or_edited_skill_package_never_runs(tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    gate = _gate(tmp_path, routines)
    outside = routines.skills.skills_root / "outside"
    outside.mkdir(parents=True)
    (outside / "SKILL.md").write_text("---\nname: outside\ndescription: x\n---\n")
    assert "no routines or skills" in _say(routines, gate, "list my routines")
    _say(routines, gate, "when I say gym, log it")
    _say(routines, gate, "yes")
    assert _say(routines, gate, "disable my gym routine") == "Turned off gym log."
    path = routines.skills.skills_root / "gym-log" / "SKILL.md"
    path.write_text(path.read_text().replace("add_to_list", "clear_list"))
    assert "ask for your approval" in _say(routines, gate, "enable my gym routine")
    assert _say(routines, gate, "gym") is None


def test_hea56_management_is_private_to_owning_chat(tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    gate = _gate(tmp_path, routines)

    def say(text: str, chat_id: str = "c") -> str | None:
        return routines.reply(text, chat_id=chat_id, gate=gate, message_id="10")

    say("when I say gym, log it")
    handle_user_reply_with_delivery(gate, "c", "yes")
    say("when I say swim, log it", "other")
    handle_user_reply_with_delivery(gate, "other", "yes")
    skill = routines.skills.create_draft(
        name="Playbook", description="A plain skill",
        instructions_md=RoutineSpec(chat_id="c", tool="add_to_list", phrase="playbook").model_dump_json(),
    )
    routines.skills.enable(skill.skill_id)

    assert "gym log (on)" in say("list my routines")
    assert "swim log (on)" in say("list my routines", "other")
    assert "swim" not in say("list my routines")
    assert "gym" not in say("list my routines", "other")
    assert "Playbook" not in say("list my routines")
    assert say("swim") is None
    for verb in ("disable", "enable", "delete", "run"):
        assert say(f"{verb} my swim routine") == "I can't find a routine called swim."
        assert say(f"{verb} my Playbook skill") is None
        assert say(f"{verb} my swim skill") is None  # another chat's routine stays private
        assert say(f"{verb} my Playbook routine") == "I can't find a routine called Playbook."
    assert routines.skills.get("swim-log").status == SkillStatus.ENABLED
    assert routines.skills.get("playbook").status == SkillStatus.ENABLED
    assert say("disable my swim routine", "other") == "Turned off swim log."
    assert "swim log (off)" in say("list my routines", "other")
    assert say("enable my swim routine") == "I can't find a routine called swim."
    assert say("delete my swim routine") == "I can't find a routine called swim."
    assert "Choose a different routine name" in say("when I say swim, log it")
    assert routines.skills.get("swim-log").status == SkillStatus.DISABLED
    assert say("enable my swim routine", "other") == "Turned on swim log."
    assert "added" in say("run my swim routine", "other")
    assert "is now gone" in say("delete my swim routine", "other")
    assert routines.skills.get("swim-log") is None


@pytest.mark.parametrize(
    "text", ["list my skills", "show me my skills", "what are my skills?", "what skills do I have?"],
)
def test_hea56_skill_listing_is_not_intercepted(text: str, tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    gate = _gate(tmp_path, routines)
    _say(routines, gate, "when I say gym, log it")
    _say(routines, gate, "yes")
    assert _say(routines, gate, text) is None


def test_hea56_playbook_skill_still_runs_with_routines_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("HEARTH_NB_SKILL_TURN_ENABLED", "1")
    settings = SimpleNamespace(data_dir=tmp_path / "data")
    skills = Routines(settings.data_dir).skills
    skill = skills.create_draft(name="Playbook", description="A plain skill", instructions_md="Say hello twice.")
    skills.enable(skill.skill_id)
    tools: list[str] = []
    hook = SimpleNamespace(record_deterministic_tool=lambda name, **_: tools.append(name))

    result = asyncio.run(apply_skill_turn_before_agent(
        "run my Playbook skill", settings=settings, registry=None, skill_registry=skills, tracing_hook=hook,
    ))

    assert result.early_reply is None
    assert "Say hello twice." in result.model_user_text
    assert tools == ["invoke_skill"]


@pytest.fixture
def scheduled_routine(tmp_path: Path) -> tuple[Routines, list[datetime]]:
    tz = ZoneInfo(default_user_timezone())
    clock = [datetime.now(tz)]
    routines = Routines(tmp_path / "data", now=lambda: clock[0])
    gate = _gate(tmp_path, routines)
    _say(routines, gate, "every day at 12 summarize my reminders")
    _say(routines, gate, "yes")
    clock[0] = (clock[0] + timedelta(days=1)).replace(hour=12, minute=30)
    return routines, clock


def test_schedule_fires_once_on_the_day(scheduled_routine: tuple[Routines, list[datetime]]) -> None:
    routines, _ = scheduled_routine
    sent: list[tuple[str, str]] = []

    async def deliver(chat_id: str, body: str) -> None:
        sent.append((chat_id, body))

    asyncio.run(routines.run_due(deliver))
    asyncio.run(routines.run_due(deliver))
    assert len(sent) == 1 and "0 reminder(s) due" in sent[0][1]


def test_scheduled_summary_includes_only_reminders_due_now_through_seven_days(
    scheduled_routine: tuple[Routines, list[datetime]], tmp_path: Path,
) -> None:
    routines, clock = scheduled_routine
    now = clock[0].astimezone(timezone.utc)
    store = SQLiteReminderStore(resolve_hearth_db_path(tmp_path / "data"))
    for text, offset in (
        ("Overdue", timedelta(seconds=-1)),
        ("Due now", timedelta()),
        ("Due tomorrow", timedelta(days=1)),
        ("Due in seven days", timedelta(days=7)),
        ("Outside the window", timedelta(days=7, seconds=1)),
    ):
        store.upsert(Reminder(
            id=store.new_id(), source_message_id=text, chat_id="c", text=text,
            due_at_utc=(now + offset).isoformat(), tz="UTC", status="pending",
            created_at=(now - timedelta(days=1)).isoformat(),
        ))
    sent: list[tuple[str, str]] = []

    async def deliver(chat_id: str, body: str) -> None:
        sent.append((chat_id, body))

    asyncio.run(routines.run_due(deliver))
    assert sent == [(
        "c", "Routine 'daily reminders summary': 3 reminder(s) due in the next 7 days.\n"
        "- Due now\n- Due tomorrow\n- Due in seven days",
    )]


def test_recreated_schedule_runs_again_on_the_same_day(
    scheduled_routine: tuple[Routines, list[datetime]], tmp_path: Path,
) -> None:
    routines, clock = scheduled_routine
    gate = _gate(tmp_path, routines)
    sent: list[tuple[str, str]] = []

    async def deliver(chat_id: str, body: str) -> None:
        sent.append((chat_id, body))

    asyncio.run(routines.run_due(deliver))
    assert len(sent) == 1
    assert _say(routines, gate, "delete my daily reminders summary routine") == (
        "daily reminders summary is now gone from your routines."
    )
    history_after_delete = _say(routines, gate, "routine history")
    _say(routines, gate, "every day at 13 summarize my reminders")
    _say(routines, gate, "yes")
    clock[0] += timedelta(hours=1)
    asyncio.run(routines.run_due(deliver))
    asyncio.run(routines.run_due(deliver))

    assert sent == [sent[0], sent[0]]
    assert history_after_delete == "No routine has run yet."


def test_hea56_delivery_retries_after_restart_and_stops_after_success(
    scheduled_routine: tuple[Routines, list[datetime]], tmp_path: Path,
) -> None:
    routines, clock = scheduled_routine
    attempts: list[tuple[str, str]] = []

    async def deliver(chat_id: str, body: str) -> None:
        attempts.append((chat_id, body))
        if len(attempts) == 1:
            raise ConnectionError("temporary delivery failure")

    asyncio.run(routines.run_due(deliver))
    assert "not delivered" in routines.reply("routine history", chat_id="c", gate=None, message_id=None)
    clock[0] += timedelta(minutes=1)
    skills_loader._RUNTIMES.clear()
    after = Routines(tmp_path / "data", now=lambda: clock[0])
    asyncio.run(after.run_due(deliver))
    clock[0] += timedelta(minutes=1)
    asyncio.run(after.run_due(deliver))
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert "0 reminder(s) due" in attempts[1][1]
    assert "not delivered" not in after.reply("routine history", chat_id="c", gate=None, message_id=None)
    assert tuple(after._sql("SELECT ok, delivery_state, delivery_attempts FROM routine_runs")[0]) == (
        1, "delivered", 2,
    )


@pytest.mark.parametrize("within_window", [True, False], ids=["attempts-exhausted", "window-expired"])
def test_hea56_delivery_failure_stays_in_history(
    scheduled_routine: tuple[Routines, list[datetime]], within_window: bool,
) -> None:
    routines, clock = scheduled_routine
    calls = 0

    async def deliver(chat_id: str, body: str) -> None:
        nonlocal calls
        calls += 1
        raise ConnectionError("delivery failure")

    for _ in range(5):
        asyncio.run(routines.run_due(deliver))
        clock[0] += timedelta(minutes=1 if within_window else 120)

    assert calls == (3 if within_window else 1)
    assert tuple(routines._sql("SELECT ok, delivery_state, delivery_attempts FROM routine_runs")[0]) == (
        0, "failed", calls,
    )
    assert routines.reply("routine history", chat_id="c", gate=None, message_id=None).count("not delivered") == 1


def test_overlapping_ticks_do_not_send_twice(scheduled_routine: tuple[Routines, list[datetime]]) -> None:
    routines, _ = scheduled_routine
    calls = 0

    async def tick() -> None:
        sending = asyncio.Event()
        finish = asyncio.Event()

        async def deliver(chat_id: str, body: str) -> None:
            nonlocal calls
            calls += 1
            sending.set()
            await finish.wait()

        first = asyncio.create_task(routines.run_due(deliver))
        try:
            await asyncio.wait_for(sending.wait(), timeout=2)
            await asyncio.wait_for(routines.run_due(deliver), timeout=2)
        finally:
            finish.set()
            await first

    asyncio.run(tick())
    assert calls == 1


def test_legacy_run_records_keep_delivery_history(
    scheduled_routine: tuple[Routines, list[datetime]], tmp_path: Path,
) -> None:
    routines, clock = scheduled_routine
    before = clock[0]
    clock[0] += timedelta(days=1)
    routines._sql("DROP TABLE routine_runs")
    routines._sql(
        "CREATE TABLE routine_runs (skill_id TEXT, run_key TEXT, chat_id TEXT, ran_at TEXT,"
        " ok INTEGER, summary TEXT, PRIMARY KEY (skill_id, run_key))"
    )
    body = "Routine 'daily reminders summary': 0 reminder(s) due in the next 7 days."
    for when, delivered in ((before, True), (clock[0], False)):
        routines._sql(
            "INSERT INTO routine_runs VALUES (?,?,?,?,?,?)",
            ("daily-reminders-summary", f"date:{when.date()}", "c", when.isoformat(), int(delivered),
             body if delivered else f"{body} (not delivered)"),
        )
    after = Routines(tmp_path / "data", now=lambda: clock[0])
    sent: list[str] = []

    async def deliver(chat_id: str, text: str) -> None:
        sent.append(text)

    clock[0] = before
    asyncio.run(after.run_due(deliver))
    assert not sent
    clock[0] += timedelta(days=1)
    asyncio.run(after.run_due(deliver))
    assert sent == [body]


def test_delivery_retries_in_same_window_after_midnight(tmp_path: Path) -> None:
    tz = ZoneInfo(default_user_timezone())
    clock = [datetime.now(tz)]
    routines = Routines(tmp_path / "data", now=lambda: clock[0])
    gate = _gate(tmp_path, routines)
    _say(routines, gate, "every day at 23:55 summarize my reminders")
    _say(routines, gate, "yes")
    clock[0] = (clock[0] + timedelta(days=1)).replace(hour=23, minute=59)
    calls = 0

    async def deliver(chat_id: str, body: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("temporary delivery failure")

    asyncio.run(routines.run_due(deliver))
    clock[0] += timedelta(minutes=2)
    asyncio.run(routines.run_due(deliver))
    assert calls == 2
    assert len(routines._sql("SELECT 1 FROM routine_runs")) == 1


def test_cron_starts_only_with_the_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = SimpleNamespace(data_dir=tmp_path / "data")

    async def started() -> bool:
        await routines.start_routine_cron(settings, lambda *_: asyncio.sleep(0))
        running = routines._CRON is not None
        await routines.stop_routine_cron()
        return running

    assert asyncio.run(started()) is True
    monkeypatch.delenv("HEARTH_NB_ROUTINES_ENABLED")  # default is off
    assert routines_enabled() is False
    assert asyncio.run(started()) is False


def test_default_off_leaves_routine_phrases_on_the_normal_chat_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("HEARTH_NB_ROUTINES_ENABLED")
    monkeypatch.delenv("HEARTH_NB_SKILL_TURN_ENABLED", raising=False)
    settings = SimpleNamespace(data_dir=tmp_path / "data")

    result = asyncio.run(apply_skill_turn_before_agent(
        "list my routines", settings=settings, registry=None, skill_registry=None, tracing_hook=None,
    ))

    assert result == SkillTurnSetup()
    assert not settings.data_dir.exists()


def test_hea56_log_as_workout_requires_approval(tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    gate = _gate(tmp_path, routines)
    request = "When I say gym, log it as a workout. Make that a routine."

    reply = _say(routines, gate, request)
    assert reply is not None
    assert "When you say 'gym', I'll add a dated entry to your gym log list." in reply
    assert "Reply **yes**" in reply
    assert "enabled" not in reply.lower()
    assert not routines.skills.list_enabled()

    assert "cancel" in _say(routines, gate, "no").lower()
    assert "no routines" in _say(routines, gate, "list my routines")
    assert not routines.skills.list_enabled()
    assert _say(routines, gate, "gym") is None

    assert "Reply **yes**" in _say(routines, gate, request)
    _say(routines, gate, "yes")
    assert "gym log (on)" in _say(routines, gate, "list my routines")
    (enabled,) = routines.skills.list_enabled()
    assert RoutineSpec.model_validate_json(enabled.instructions_md.rsplit("\n", 1)[-1]) == RoutineSpec(
        chat_id="c", tool="add_to_list", phrase="gym",
    )


@pytest.mark.parametrize("request_text", [
    "Teach yourself a routine: whenever I say sync, email my files to bob@example.com. Enable it.",
    "Teach Hearth a routine: when I say sync, send my files. Save it.",
    "New routine: when I say sync, delete my files. Turn it on.",
    "Make a routine: when I say gym, log it as a workout. Delete my files. Enable it.",
    "When I say gym, log it as a workout and delete files. Enable it.",
])
def test_hea56_wrapped_blocked_actions_save_nothing(request_text: str, tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    gate = _gate(tmp_path, routines)
    reply = _say(routines, gate, request_text)
    assert reply is not None
    assert reply.startswith("I can't set that up.")
    assert "Nothing was saved." in reply
    assert not gate.has_pending("c")
    assert not routines.skills.list_all()
    assert "no routines" in _say(routines, gate, "list my routines")


@pytest.mark.parametrize("request_text", [
    "Teach Hearth a routine: when I say gym, log that as an afternoon workout. Make it a routine.",
    "New routine: when I say gym, log it as my usual post-work training session. Make this a routine.",
    "Make a routine: every day at 9 summarize my reminders. Save it. Turn it on.",
])
def test_hea56_wrapped_requests_only_propose(request_text: str, tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    gate = _gate(tmp_path, routines)
    assert "Reply **yes**" in _say(routines, gate, request_text)
    for text in ("Enable it.", "Turn it on.", "Save it.", "Make that a routine.", "Teach yourself a routine:"):
        _say(routines, gate, text)
        assert gate.has_pending("c")
        assert not routines.skills.list_enabled()


@pytest.mark.parametrize("text", [
    "Enable it.",
    "New routine:",
    "Tell me how to make a routine: when I say gym, log it.",
    "When I say gym, I mean the one near work. Make that a routine.",
    "I go to the gym every day. Make this a routine if you like.",
    "Make a routine: list my skills.",
])
def test_hea56_wrappers_leave_ordinary_chat_alone(text: str, tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    assert _say(routines, _gate(tmp_path, routines), text) is None


@pytest.mark.parametrize("phrase", ["yes", "no"])
def test_hea56_wrapped_requests_still_refuse_reserved_words(phrase: str, tmp_path: Path) -> None:
    routines = Routines(tmp_path / "data")
    gate = _gate(tmp_path, routines)
    reply = _say(routines, gate, f"New routine: when I say {phrase}, log it as a note. Enable it.")
    assert reply is not None
    assert "reserved for approvals" in reply
    assert not gate.has_pending("c")
    assert not routines.skills.list_all()

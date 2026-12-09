"""HEA-56: user-taught routines (hermetic; no Ollama, no Telegram)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb.app import HearthSettings, chat
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.lists.runtime import reset_lists_store_for_tests
from hearth_nb.skills import loader as skills_loader
from hearth_nb.skills import routines
from hearth_nb.skills.enable import make_skill_enable_executor
from hearth_nb.skills.routines import Routines, RoutineSpec, routines_enabled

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
        return gate.handle_user_reply("c", text)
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
            chat(turn["say"], settings=settings, approval_gate=gate, chat_id="c", source_message_id=str(i))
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
    assert "no routines or skills" in _say(routines, gate, "list my skills")
    _say(routines, gate, "when I say gym, log it")
    _say(routines, gate, "yes")
    path = routines.skills.skills_root / "gym-log" / "SKILL.md"
    path.write_text(path.read_text().replace("add_to_list", "clear_list"))
    assert _say(routines, gate, "gym") is None


def test_schedule_fires_once_on_the_day(tmp_path: Path) -> None:
    clock = [datetime.now(timezone.utc)]
    routines = Routines(tmp_path / "data", now=lambda: clock[0])
    gate = _gate(tmp_path, routines)
    _say(routines, gate, "every day at 12 summarize my reminders")
    _say(routines, gate, "yes")
    sent: list[tuple[str, str]] = []

    async def deliver(chat_id: str, body: str) -> None:
        sent.append((chat_id, body))

    # 20:30 UTC tomorrow is just after noon in the default zone (America/Los_Angeles).
    day = (clock[0] + timedelta(days=1)).date()
    clock[0] = datetime(day.year, day.month, day.day, 20, 30, tzinfo=timezone.utc)
    asyncio.run(routines.run_due(deliver))
    asyncio.run(routines.run_due(deliver))
    assert len(sent) == 1 and "0 reminder(s) due" in sent[0][1]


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

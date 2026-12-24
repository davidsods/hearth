"""HEA-336 slice 2: create/list/remove behind a yes, through the real gate and persisted store."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from hearth_nb import scheduled_tasks as st
from hearth_nb.approvals import ApprovalGate, PERSISTED_APPROVALS_FLAG, PendingApprovalStore
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.routines import register_routine_executor
from hearth_nb.scheduled_tasks.turn import handle_scheduled_task_turn
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.tools.registry import wrap_tool
from hearth_nb.tools.scheduled_tasks import scheduled_task_tools

CHAT, USER = "chat1", "user1"
CREATE = "every weekday at 8am, brief me on my calendar and email"


def _gate(tmp_path: Path, chat: str = CHAT) -> ApprovalGate:
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "nb" / "hearth.db"))
    register_routine_executor(gate, tmp_path)
    for tool in scheduled_task_tools():
        wrap_tool(tool, gate=gate, chat_id=chat)  # registers the after-yes executors
    return gate


def _say(gate: ApprovalGate, tmp_path: Path, text: str, chat: str = CHAT, user: str = USER) -> str | None:
    return asyncio.run(handle_scheduled_task_turn(text, chat_id=chat, data_dir=tmp_path, approval_gate=gate, user_id=user))


def _yes(gate: ApprovalGate, chat: str = CHAT, user: str = USER) -> str:
    gate.mark_confirm_shown(chat)
    out = gate.handle_user_reply(chat, "yes", user_id=user)
    return str(asyncio.run(out) if inspect.isawaitable(out) else out)


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "true")
    monkeypatch.setattr(st, "runner_ready", lambda: True)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    yield
    drop_hearth_db_handle(tmp_path / "nb" / "hearth.db")


def _jobs(tmp_path: Path, chat: str = CHAT):
    return open_store(tmp_path).list_for_chat(chat)


def test_create_asks_then_saves_only_after_yes(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    prompt = _say(gate, tmp_path, CREATE)
    assert prompt and "Every weekday at 8:00 AM" in prompt and "brief me on my calendar and email" in prompt
    assert _jobs(tmp_path) == []  # nothing saved before the yes
    out = _yes(gate)
    assert "Done" in out
    (job,) = _jobs(tmp_path)
    assert (job.cron_expr, job.chat_id) == ("0 8 * * 1-5", CHAT)


def test_no_saves_nothing(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    _say(gate, tmp_path, CREATE)
    gate.mark_confirm_shown(CHAT)
    gate.handle_user_reply(CHAT, "no", user_id=USER)
    assert _jobs(tmp_path) == []


def test_other_user_cannot_approve(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    _say(gate, tmp_path, CREATE)
    gate.mark_confirm_shown(CHAT)
    gate.handle_user_reply(CHAT, "yes", user_id="intruder")
    assert _jobs(tmp_path) == []


def test_job_survives_restart(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    _say(gate, tmp_path, CREATE)
    _yes(gate)
    drop_hearth_db_handle(tmp_path / "nb" / "hearth.db")  # daemon restart
    (job,) = open_store(tmp_path).list_for_chat(CHAT)
    assert job.request_text.startswith("brief me")


def test_yes_after_restart_still_executes(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    _say(gate, tmp_path, CREATE)
    drop_hearth_db_handle(tmp_path / "nb" / "hearth.db")
    assert "Done" in _yes(_gate(tmp_path))  # fresh gate, executors re-registered from the tools
    assert len(_jobs(tmp_path)) == 1


def test_list_needs_no_approval(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    assert _say(gate, tmp_path, "what do I have scheduled?") == "You don't have anything scheduled."
    _say(gate, tmp_path, CREATE)
    _yes(gate)
    listing = _say(gate, tmp_path, "what do I have scheduled?")
    assert listing and "1. Every weekday at 8:00 AM: brief me on my calendar and email" in listing
    assert gate.get_pending(CHAT) is None


def test_list_is_per_chat(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    _say(gate, tmp_path, CREATE)
    _yes(gate)
    assert _say(_gate(tmp_path, "other"), tmp_path, "what do I have scheduled?", chat="other") == (
        "You don't have anything scheduled."
    )


def test_stop_asks_then_removes_after_yes(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    _say(gate, tmp_path, CREATE)
    _yes(gate)
    prompt = _say(gate, tmp_path, "stop the morning brief")
    assert prompt and "brief me on my calendar and email" in prompt
    assert len(_jobs(tmp_path)) == 1  # still there until the yes
    assert "Stopped" in _yes(gate)
    assert _jobs(tmp_path) == []


def test_stop_unrelated_falls_through(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    assert _say(gate, tmp_path, "stop the music") is None  # no jobs
    _say(gate, tmp_path, CREATE)
    _yes(gate)
    assert _say(gate, tmp_path, "stop the music") is None  # job exists, no match


def test_stop_ambiguous_asks_which_and_requests_nothing(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    for text in (CREATE, "every day at 6pm, brief me on tomorrow's weather"):
        _say(gate, tmp_path, text)
        _yes(gate)
    reply = _say(gate, tmp_path, "stop the brief")
    assert reply and "Which one" in reply
    assert gate.get_pending(CHAT) is None


def test_ambiguous_time_asks_and_requests_nothing(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    assert "AM or" in (_say(gate, tmp_path, "every day at 5 brief me") or "")
    assert gate.get_pending(CHAT) is None


def test_runner_not_ready_refuses_before_asking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "runner_ready", lambda: False)
    gate = _gate(tmp_path)
    assert "did not save" in (_say(gate, tmp_path, CREATE) or "")
    assert gate.get_pending(CHAT) is None and _jobs(tmp_path) == []


def test_flag_off_does_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED")
    assert _say(_gate(tmp_path), tmp_path, CREATE) is None


def test_other_chat_cannot_remove_a_job(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    _say(gate, tmp_path, CREATE)
    _yes(gate)
    (job,) = _jobs(tmp_path)
    other = _gate(tmp_path, "other")
    other.request(
        "other", action_type="unschedule_task",
        impact=__import__("hearth_nb.approvals", fromlist=["ImpactTag"]).ImpactTag.DESTRUCTIVE,
        summary="x", payload={"job_id": job.id, "_hearth_chat_id": "other"}, user_id=USER,
    )
    _yes(other, "other")
    assert len(_jobs(tmp_path)) == 1  # chat 'other' cannot remove chat1's job

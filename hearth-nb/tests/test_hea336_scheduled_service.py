"""HEA-336 slice 3b: create -> clock tick -> delivered reply, through the real handler, gate, store and runner.

The clock is faked (the nb eval engine cannot advance time), so this is the round-trip proof.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from pathlib import Path
from typing import Any

import pytest
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import scheduled_tasks as st
from hearth_nb.app import HearthOllamaProvider
from hearth_nb.approvals import ApprovalGate, PERSISTED_APPROVALS_FLAG, PendingApprovalStore
from hearth_nb.scheduled_tasks import service as svc_mod
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.runner import run_scheduled_request
from hearth_nb.scheduled_tasks.service import ScheduledTaskService
from hearth_nb.scheduled_tasks.turn import handle_scheduled_task_turn
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.tools.registry import wrap_tool
from hearth_nb.tools.scheduled_tasks import scheduled_task_tools

CHAT, USER = "chat1", "user1"
EVENT = "Dentist 9:30 with Dr. Okafor (fixture event)"
DAY = 86_400


class _Calendar(Tool):
    calls: list[dict]

    def __init__(self) -> None:
        self.calls = []

    name = property(lambda self: "list_calendar_events")
    description = property(lambda self: "fake calendar")
    parameters = property(lambda self: {"type": "object", "properties": {}, "required": []})

    async def execute(self, **kw: Any) -> ToolResult:
        self.calls.append(kw)
        return ToolResult(EVENT)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "true")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr(st, "runner_ready", lambda: True)  # creation is gated on a live clock
    db = tmp_path / "nb" / "hearth.db"
    gate = ApprovalGate(PendingApprovalStore(db))
    for tool in scheduled_task_tools():
        wrap_tool(tool, gate=gate, chat_id=CHAT)
    yield gate
    drop_hearth_db_handle(db)


def _script(monkeypatch: pytest.MonkeyPatch) -> list[list[dict]]:
    """Call the calendar tool, then answer with what the tool returned."""
    seen: list[list[dict]] = []

    async def respond(self, *args, **kwargs):
        messages = kwargs.get("messages") or (args[0] if args else [])
        seen.append(messages)
        tool_text = next((m["content"] for m in messages if m.get("role") == "tool"), None)
        if tool_text is None:
            return LLMResponse(
                content=None, tool_calls=[ToolCallRequest("c1", "list_calendar_events", {})], finish_reason="tool_calls"
            )
        return LLMResponse(content=f"Today: {tool_text}", tool_calls=[], finish_reason="stop")

    monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)
    return seen


def _create(gate: ApprovalGate, tmp_path: Path) -> None:
    asyncio.run(handle_scheduled_task_turn(
        "every day at 8am, tell me what is on my calendar",
        chat_id=CHAT, data_dir=tmp_path, approval_gate=gate, user_id=USER,
    ))
    gate.mark_confirm_shown(CHAT)
    out = gate.handle_user_reply(CHAT, "yes", user_id=USER)
    asyncio.run(out) if inspect.isawaitable(out) else out


def _service(tmp_path: Path, gate: ApprovalGate, clock: list[float], sent: list, calendar: _Calendar, **kw):
    async def runner(job):
        return await run_scheduled_request(job, settings=None, tool_pool=[calendar], approval_gate=gate)

    async def deliver(chat_id: str, body: str) -> None:
        sent.append((chat_id, body))

    return ScheduledTaskService(tmp_path, runner=runner, deliver=deliver, clock=lambda: clock[0], **kw)


def test_round_trip_create_fire_once_catch_up_once_then_remove(env, tmp_path, monkeypatch) -> None:
    _script(monkeypatch)
    _create(env, tmp_path)
    (job,) = open_store(tmp_path).list_for_chat(CHAT)
    t0 = time.time()
    clock, sent, cal = [t0], [], _Calendar()
    service = _service(tmp_path, env, clock, sent, cal)

    asyncio.run(service.tick())
    assert sent == []  # nothing due yet

    clock[0] = t0 + 2 * DAY
    asyncio.run(service.tick())
    assert len(sent) == 1 and sent[0][0] == CHAT and EVENT in sent[0][1]  # graded from the fixture
    assert len(cal.calls) == 1
    asyncio.run(service.tick())
    assert len(sent) == 1  # the same slot never fires twice

    clock[0] = t0 + 6 * DAY  # asleep for days: one catch-up run, not one per missed day
    asyncio.run(service.tick())
    asyncio.run(service.tick())
    assert len(sent) == 2

    assert open_store(tmp_path).remove(job.id, CHAT)
    clock[0] = t0 + 9 * DAY
    asyncio.run(service.tick())
    assert len(sent) == 2  # removed jobs never run


def test_failed_run_sends_one_notice_and_does_not_retry_the_slot(env, tmp_path) -> None:
    _create(env, tmp_path)
    t0 = time.time()
    clock, sent = [t0 + 2 * DAY], []

    async def boom(job):
        raise RuntimeError("secret sk-ABCDEF1234567890abcdef detail")

    async def deliver(chat_id, body):
        sent.append(body)

    service = ScheduledTaskService(tmp_path, runner=boom, deliver=deliver, clock=lambda: clock[0])
    asyncio.run(service.tick())
    asyncio.run(service.tick())
    assert len(sent) == 1 and "couldn't run" in sent[0] and "sk-" not in sent[0]


def test_unlisted_chat_is_skipped_without_consuming_the_slot(env, tmp_path) -> None:
    _create(env, tmp_path)
    clock, sent, ran = [time.time() + 2 * DAY], [], []

    async def runner(job):
        ran.append(job.id)

    async def deliver(chat_id, body):
        sent.append(body)

    open_ok = [False]
    service = ScheduledTaskService(
        tmp_path, runner=runner, deliver=deliver, chat_allowed=lambda c: open_ok[0], clock=lambda: clock[0]
    )
    asyncio.run(service.tick())
    assert ran == [] and sent == []
    open_ok[0] = True
    assert open_store(tmp_path).due(int(clock[0] * 1000))  # still due


def test_held_write_is_delivered_then_marked_shown_and_never_executed(env, tmp_path, monkeypatch) -> None:
    from hearth_nb.scheduled_tasks.runner import ScheduledRunResult

    _create(env, tmp_path)
    clock, sent, shown = [time.time() + 2 * DAY], [], []

    async def runner(job):
        return ScheduledRunResult("Draft ready.\nReply yes to send.", True)

    async def deliver(chat_id, body):
        sent.append(body)

    service = ScheduledTaskService(
        tmp_path, runner=runner, deliver=deliver, confirm_shown=shown.append, clock=lambda: clock[0]
    )
    asyncio.run(service.tick())
    assert shown == [CHAT] and "Reply yes" in sent[0]

    # A failed delivery must not mark the confirm as shown (the user never saw it).
    shown.clear()
    (job,) = open_store(tmp_path).list_for_chat(CHAT)
    clock[0] += DAY * 3

    async def bad_deliver(chat_id, body):
        raise OSError("down")

    service2 = ScheduledTaskService(
        tmp_path, runner=runner, deliver=bad_deliver, confirm_shown=shown.append, clock=lambda: clock[0]
    )
    asyncio.run(service2.tick())
    assert shown == []


def test_runner_ready_tracks_a_running_service(env, tmp_path, monkeypatch) -> None:
    monkeypatch.undo()  # drop the fixture's always-ready stub; test the real signal
    assert st.runner_ready() is False

    async def go():
        async def runner(job):
            return None

        async def deliver(c, b):
            return None

        service = ScheduledTaskService(tmp_path, runner=runner, deliver=deliver)
        monkeypatch.setattr(svc_mod, "_ACTIVE", service)
        assert st.runner_ready() is False  # constructed but not started
        await service.start()
        try:
            assert st.runner_ready() is True
        finally:
            await service.stop()
        assert st.runner_ready() is False

    asyncio.run(go())


def test_ensure_is_a_noop_with_the_flag_off(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", raising=False)
    monkeypatch.setattr(svc_mod, "_ACTIVE", None)

    async def deliver(c, b):
        return None

    asyncio.run(svc_mod.ensure_scheduled_task_delivery(object(), deliver))
    assert svc_mod._ACTIVE is None


def test_plain_reply_does_not_mark_any_confirm_shown(env, tmp_path) -> None:
    from hearth_nb.scheduled_tasks.runner import ScheduledRunResult

    _create(env, tmp_path)
    shown: list[str] = []

    async def runner(job):
        return ScheduledRunResult("All clear.", False)

    async def deliver(chat_id, body):
        return None

    service = ScheduledTaskService(
        tmp_path, runner=runner, deliver=deliver, confirm_shown=shown.append,
        clock=lambda: time.time() + 2 * DAY,
    )
    asyncio.run(service.tick())
    assert shown == []

"""HEA-136: approvals golden text, registry seal, 100% tagged pause / 0 runs without yes."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

import pytest

from approval_test_helpers import (
    handle_user_reply_with_delivery,
    simulate_confirm_prompt_delivered_for_test,
)
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore, parse_confirmation
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.registry import TOOL_IMPACT, RegistrySealError, assert_registry_wrapped, wrap_tool
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.filesystem import ReadFileTool
from nanobot.agent.tools.registry import ToolRegistry

GATED = [
    ("send_email", {"to_address": "a@b.com", "subject": "s", "body": "b"}),
    ("create_event", {"title": "T", "start": "2026-06-01T10:00:00", "end": "2026-06-01T11:00:00"}),
    ("propose_skill", {"name": "n", "description": "d", "instructions": "i"}),
    ("send_outbound_message", {"recipient": "Sam", "body": "hi"}),
    ("run_shortcut", {"name": "Hearth Test"}),
    ("cancel_reminder", {"text_match": "dentist"}),
    ("update_reminder", {"text_match": "dentist", "new_title": "orthodontist"}),
    ("complete_reminder", {"text_match": "dentist"}),
    ("clear_list", {"list_name": "groceries"}),
]


class _Stub(Tool):
    def __init__(self, name: str) -> None:
        self._name, self.ran = name, 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_k: Any) -> ToolResult:
        self.ran += 1
        return ToolResult(f"ran {self._name}")


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "t.db"))


def test_golden_parse_and_prompt(gate: ApprovalGate) -> None:
    assert parse_confirmation("go ahead") is True and parse_confirmation("cancel") is False
    assert parse_confirmation("maybe") is None
    s = "Send to 'Ada': 'Hello'"
    prompt = gate.request(
        "1", action_type="outbound_send", impact=ImpactTag.OUTBOUND, summary=s, payload={}
    )
    assert "I need your approval before I do this (outbound):" in prompt
    assert "Reply **yes** to proceed, or **no** to cancel." in prompt


def test_tagged_pause_count(gate: ApprovalGate, monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.calendar_write import (
        FakeCalendarWriteBackend,
        reset_calendar_write_backend_for_tests,
        set_calendar_write_backend_for_tests,
    )
    from hearth_nb.tools.shortcuts import ShortcutRecord

    monkeypatch.setattr(
        "hearth_nb.tools.shortcuts.resolve_shortcut_name",
        lambda name: (
            ShortcutRecord(name=name, identifier="test-uuid", folder=None),
            None,
        ),
    )
    set_calendar_write_backend_for_tests(FakeCalendarWriteBackend())
    try:

        async def _run() -> tuple[int, int]:
            runs = paused = 0
            for name, args in GATED:
                t = _Stub(name)
                await wrap_tool(t, gate=gate, chat_id=name).execute(**args)
                runs += t.ran
                paused += int(gate.has_pending(name))
            return runs, paused

        runs, paused = asyncio.run(_run())
        assert runs == 0 and paused == len(GATED)
    finally:
        reset_calendar_write_backend_for_tests()


def test_yes_executes_after_confirm_delivered_refuses_when_not(
    gate: ApprovalGate,
) -> None:
    async def _run() -> tuple[str | None, str | None]:
        t = _Stub("send_email")
        out = await wrap_tool(t, gate=gate, chat_id="d").execute(
            to_address="a@b.com", subject="s", body="b"
        )
        blocked = gate.handle_user_reply("d", "yes")
        simulate_confirm_prompt_delivered_for_test(gate, "d", reply=str(out))
        ran = gate.handle_user_reply("d", "yes")
        return blocked, ran

    blocked, ran = asyncio.run(_run())
    assert blocked and "need your approval" in blocked.lower()
    assert "ran send_email" in (ran or "")


def test_runs_after_yes(gate: ApprovalGate) -> None:
    async def _run() -> str | None:
        t = _Stub("send_email")
        await wrap_tool(t, gate=gate, chat_id="y").execute(
            to_address="a@b.com", subject="s", body="b"
        )
        assert t.ran == 0
        return handle_user_reply_with_delivery(gate, "y", "yes")

    assert "ran send_email" in (asyncio.run(_run()) or "")


def test_fail_closed_and_registry_wrap(gate: ApprovalGate) -> None:
    with pytest.raises(RegistrySealError):
        wrap_tool(ReadFileTool(), gate=gate, chat_id="x")
    reg = ToolRegistry()
    reg.register(wrap_tool(_Stub("list_preferences"), gate=gate, chat_id="r"))
    assert_registry_wrapped(reg)
    assert isinstance(reg.get("list_preferences"), ApprovalGatedTool)


def test_before_execute_hook_cannot_veto() -> None:
    from nanobot.agent.tools import execution as ex

    s = inspect.getsource(ex._execute_tool_call_inner)
    assert s.index("before_execute_tool") < s.index("await tool.execute")


def test_tagged_pause_again_after_prior_yes_with_thread_history(
    gate: ApprovalGate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEA-194/HEA-136: replayed history must not satisfy a new gated action without yes."""
    monkeypatch.setenv("HEARTH_NB_THREAD_HISTORY_ENABLED", "1")
    data = tmp_path / "data"
    (data / "nb").mkdir(parents=True)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    from hearth_nb.app import load_settings, remember_channel_turn

    settings = load_settings()

    async def _rounds() -> tuple[int, int]:
        t = _Stub("clear_list")
        wrapped = wrap_tool(t, gate=gate, chat_id="h")

        await wrapped.execute(list_name="groceries")
        assert t.ran == 0 and gate.has_pending("h")
        approved = handle_user_reply_with_delivery(gate, "h", "yes") or ""
        assert "ran clear_list" in approved and t.ran == 1
        remember_channel_turn(settings, "h", "yes", approved)

        await wrapped.execute(list_name="chores")
        return t.ran, int(gate.has_pending("h"))

    runs, paused = asyncio.run(_rounds())
    assert runs == 1 and paused == 1
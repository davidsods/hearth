"""HEA-86: Apple Shortcuts tools (flag-gated, approval-wrapped, hermetic CLI fake)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.egress_policy import LOCAL_ONLY_EGRESS_TOOLS, summarize
from hearth_nb.tools.catalog import tool_name_offered_to_model
from hearth_nb.tools.gated import bind_agent_event_loop, _AGENT_LOOP
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import build_routed_tool_registry, wrap_tool
from hearth_nb.tools.shortcuts import (
    RunShortcutTool,
    list_shortcut_names,
    nb_shortcuts_enabled,
    set_shortcuts_runner_for_tests,
    shortcut_tools,
    validate_shortcut_name,
)
from hearth_nb.action_verify import MSG_STUB_LISTS, ToolResultRecord, stub_capability_template
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.lists.runtime import user_message_requests_list_action
from hearth_nb.turn_policy import route_turn


@dataclass
class _FakeShortcutsRunner:
    list_body: str = "Hearth Test\nLights On\n"
    runs: list[list[str]] = field(default_factory=list)
    fail_list: bool = False
    hang_on_run: bool = False
    run_stdout: str = "2026-12-07"

    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]:
        del timeout
        if argv[:1] == ["list"]:
            if self.fail_list:
                return 1, "", "list failed"
            return 0, self.list_body, ""
        if argv[:1] == ["run"]:
            self.runs.append(list(argv))
            if self.hang_on_run:
                raise TimeoutError("shortcuts CLI timed out after 60s")
            name = argv[1] if len(argv) > 1 else ""
            return 0, f"ran:{name}", ""
        return 127, "", f"unexpected argv {argv!r}"


@pytest.fixture(autouse=True)
def _reset_shortcuts_runner() -> None:
    set_shortcuts_runner_for_tests(None)


@pytest.fixture(autouse=True)
def _reset_agent_loop() -> None:
    _AGENT_LOOP.set(None)


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


def test_flag_off_registers_no_shortcut_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_SHORTCUTS_ENABLED", raising=False)
    assert nb_shortcuts_enabled() is False
    assert shortcut_tools() == []
    names = [t.name for t in build_hearth_tool_pool()]
    assert "list_shortcuts" not in names
    assert "run_shortcut" not in names
    assert tool_name_offered_to_model("run_shortcut") is False


def test_list_shortcuts_reads_fake_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    set_shortcuts_runner_for_tests(_FakeShortcutsRunner())
    names, err = list_shortcut_names()
    assert err is None
    assert names == ["Hearth Test", "Lights On"]


def test_confirm_then_run_shortcut(monkeypatch: pytest.MonkeyPatch, gate: ApprovalGate) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    fake = _FakeShortcutsRunner()
    set_shortcuts_runner_for_tests(fake)

    async def _run() -> None:
        token = bind_agent_event_loop(asyncio.get_running_loop())
        wrapped = build_routed_tool_registry(
            shortcut_tools(),
            user_text="Run my Hearth Test shortcut",
            route=route_turn("Run my Hearth Test shortcut"),
            gate=gate,
            chat_id="sc-yes",
        ).get("run_shortcut")
        assert wrapped is not None
        out = await wrapped.execute(name="Hearth Test")
        assert "APPROVAL_REQUIRED" in str(out)
        reply = await asyncio.to_thread(gate.handle_user_reply, "sc-yes", "yes")
        assert reply is not None
        assert "Shortcut 'Hearth Test' finished." in reply
        assert fake.runs == [["run", "Hearth Test"]]
        _AGENT_LOOP.reset(token)

    asyncio.run(_run())


def test_deny_does_not_run_shortcut(monkeypatch: pytest.MonkeyPatch, gate: ApprovalGate) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    fake = _FakeShortcutsRunner()
    set_shortcuts_runner_for_tests(fake)

    async def _run() -> None:
        token = bind_agent_event_loop(asyncio.get_running_loop())
        wrapped = wrap_tool(RunShortcutTool(), gate=gate, chat_id="sc-no")
        await wrapped.execute(name="Hearth Test")
        reply = gate.handle_user_reply("sc-no", "no")
        assert reply and "Cancelled" in reply
        assert fake.runs == []
        _AGENT_LOOP.reset(token)

    asyncio.run(_run())


def test_unknown_shortcut_name_lists_suggestions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    set_shortcuts_runner_for_tests(_FakeShortcutsRunner())
    _canonical, err = validate_shortcut_name("Hearth Tset")
    assert _canonical is None
    assert err is not None
    assert "Closest matches" in err
    assert "Hearth Test" in err
    assert "Nothing was run" in err


def test_run_shortcut_timeout(monkeypatch: pytest.MonkeyPatch, gate: ApprovalGate) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    fake = _FakeShortcutsRunner(hang_on_run=True)
    set_shortcuts_runner_for_tests(fake)

    async def _run() -> None:
        token = bind_agent_event_loop(asyncio.get_running_loop())
        wrapped = wrap_tool(RunShortcutTool(), gate=gate, chat_id="sc-to")
        await wrapped.execute(name="Hearth Test")
        reply = await asyncio.to_thread(gate.handle_user_reply, "sc-to", "yes")
        assert reply is not None
        assert "timed out" in reply.lower()
        assert fake.runs == [["run", "Hearth Test"]]
        _AGENT_LOOP.reset(token)

    asyncio.run(_run())


@pytest.mark.parametrize(
    "phrase",
    [
        "list my shortcuts",
        "what shortcuts do I have",
        "List my shortcuts?",
    ],
)
def test_shortcut_list_phrases_route_to_shortcut_intent(
    monkeypatch: pytest.MonkeyPatch, phrase: str
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_LISTS_ENABLED", raising=False)
    assert classify_turn_intent(phrase) == TurnIntent.SHORTCUT
    assert not user_message_requests_list_action(phrase)


def test_finalize_list_shortcuts_shows_names_not_tool_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "1")
    records = [
        ToolResultRecord(
            "list_shortcuts",
            "HearthIntegHarmless\nLights On\n",
            "success",
        ),
    ]
    model_reply = "• list_shortcuts"
    out = finalize_turn_reply("list my shortcuts", model_reply, tool_results=records)
    assert "HearthIntegHarmless" in out
    assert "Lights On" in out
    assert out.strip() != model_reply.strip()
    assert "• list_shortcuts" not in out


def test_finalize_list_shortcuts_flag_off_leaves_model_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_SHORTCUTS_ENABLED", raising=False)
    records = [
        ToolResultRecord("list_shortcuts", "HearthIntegHarmless\n", "success"),
    ]
    model_reply = "• list_shortcuts"
    out = finalize_turn_reply("list my shortcuts", model_reply, tool_results=records)
    assert out.strip() == model_reply.strip()


def test_list_stub_skipped_when_list_shortcuts_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_LISTS_ENABLED", raising=False)
    records = [
        ToolResultRecord("list_shortcuts", "HearthIntegHarmless\n", "success"),
    ]
    assert stub_capability_template("list my shortcuts", tool_results=records) is None


def test_named_list_stub_still_applies_for_real_list_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_LISTS_ENABLED", raising=False)
    assert user_message_requests_list_action("list my groceries")
    assert stub_capability_template("list my groceries") == MSG_STUB_LISTS


def test_local_only_egress_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(tmp_path / "egress.jsonl"))
    set_shortcuts_runner_for_tests(_FakeShortcutsRunner())
    list_shortcut_names()
    log = (tmp_path / "egress.jsonl").read_text(encoding="utf-8").splitlines()
    starts = [json.loads(line) for line in log if json.loads(line).get("phase") == "start"]
    assert {row["tool"] for row in starts} == {"list_shortcuts"}
    assert "egress_hosts" not in starts[0]
    assert "list_shortcuts" in LOCAL_ONLY_EGRESS_TOOLS

    pid = starts[0]["pid"]
    call_id = starts[0]["tool_call_id"]
    evil = {
        "ts": "2026-12-07T10:00:01Z",
        "host": "203.0.113.50",
        "port": 443,
        "resolved": "203.0.113.50",
        "pid": pid,
        "tool_call_id": call_id,
        "source": "audit-hook",
    }
    rows = log + [json.dumps(evil)]
    (tmp_path / "mix.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
    assert summarize(tmp_path / "mix.jsonl") == 1
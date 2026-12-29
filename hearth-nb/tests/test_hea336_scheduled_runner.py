"""HEA-336 slice 3a: unattended runner guard (read-only allowlist, one held approval, no auto-approve)."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.app import HearthOllamaProvider
from hearth_nb.approvals import ApprovalGate, ImpactTag, PERSISTED_APPROVALS_FLAG, PendingApprovalStore
from hearth_nb.scheduled_tasks.guard import (
    HOLDABLE_WRITE_TOOLS,
    READ_ONLY_TOOLS,
    ScheduledRunGate,
    preflight_refusal,
    scheduled_run_active,
)
from hearth_nb.scheduled_tasks.runner import run_scheduled_request
from hearth_nb.scheduled_tasks.store import ScheduledJob, SQLiteScheduledJobStore
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.store.migrations.m0009_scheduled_jobs import upgrade as create_legacy_scheduled_jobs
from hearth_nb.tools.tool_impact import TOOL_IMPACT_BY_NAME

CHAT = "chat1"


class _Fake(Tool):
    def __init__(self, name: str, result: str = "ok", params: dict | None = None) -> None:
        self._name, self._result, self.calls = name, result, []
        self._params = params or {"type": "object", "properties": {}, "required": []}

    name = property(lambda self: self._name)
    description = property(lambda self: f"fake {self._name}")
    parameters = property(lambda self: self._params)

    async def execute(self, **kw: Any) -> ToolResult:
        self.calls.append(kw)
        return ToolResult(self._result)


_MAIL = {"type": "object", "properties": {"to_address": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}}, "required": []}


def _job(text: str) -> ScheduledJob:
    return ScheduledJob("j1", CHAT, "0 8 * * 1-5", "America/Los_Angeles", "Every weekday at 8:00 AM", text, 0, None)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    db = tmp_path / "data" / "nb" / "hearth.db"
    gate = ApprovalGate(PendingApprovalStore(db))
    yield gate
    drop_hearth_db_handle(db)


def _script(monkeypatch: pytest.MonkeyPatch, *responses: LLMResponse) -> list[dict]:
    queue, seen = list(responses), []

    async def respond(self, *args, **kwargs):
        seen.append(kwargs)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)
    return seen


def _call(name: str, args: dict, cid: str = "c1") -> LLMResponse:
    return LLMResponse(content=None, tool_calls=[ToolCallRequest(cid, name, args)], finish_reason="tool_calls")


def _run(job: ScheduledJob, pool: list[Tool], gate: ApprovalGate):
    return asyncio.run(run_scheduled_request(job, settings=None, tool_pool=pool, approval_gate=gate))


def test_allowlists_are_disjoint_from_each_other_and_read_tools_carry_no_impact() -> None:
    assert not READ_ONLY_TOOLS & HOLDABLE_WRITE_TOOLS
    assert not READ_ONLY_TOOLS & set(TOOL_IMPACT_BY_NAME)
    assert HOLDABLE_WRITE_TOOLS <= set(TOOL_IMPACT_BY_NAME)
    assert not {"schedule_task", "unschedule_task", "add_note", "add_reminder", "save_preference"} & (
        READ_ONLY_TOOLS | HOLDABLE_WRITE_TOOLS
    )


def test_read_tool_runs_and_reply_comes_from_model(env, monkeypatch) -> None:
    cal = _Fake("list_calendar_events", "10:00 Standup")
    _script(monkeypatch, _call("list_calendar_events", {}), LLMResponse(content="Today: 10:00 Standup", finish_reason="stop"))
    result = _run(_job("what's on my calendar today"), [cal], env)
    assert cal.calls and "Standup" in result.reply and not result.held_approval


def test_non_allowlisted_write_tools_are_never_offered_or_executed(env, monkeypatch) -> None:
    note, pref = _Fake("add_note"), _Fake("save_preference")
    seen = _script(monkeypatch, _call("add_note", {"text": "x"}), LLMResponse(content="done", finish_reason="stop"))
    result = _run(_job("add a note that the kettle is in the cupboard"), [note, pref], env)
    assert note.calls == [] and pref.calls == []
    assert all("add_note" not in str(kw.get("tools") or "") for kw in seen)
    assert not result.held_approval and env.get_pending(CHAT) is None


def test_plain_language_routine_cannot_offer_or_hold_a_send(env, monkeypatch) -> None:
    send = _Fake("send_email", params=_MAIL)
    args = {"to_address": "someone@example.test", "subject": "List", "body": "Synthetic list"}
    seen = _script(monkeypatch, _call("send_email", args), LLMResponse(content="I can't send it.", finish_reason="stop"))
    job = replace(_job("Email my list to someone@example.test"), read_only=True)
    result = _run(job, [send], env)
    assert send.calls == [] and all("send_email" not in str(turn.get("tools") or "") for turn in seen)
    assert not result.held_approval and env.get_pending(CHAT) is None


def test_migrated_scheduled_job_keeps_approval_gated_send_after_pause_and_resume(env, monkeypatch, tmp_path):
    path = tmp_path / "legacy.db"
    job = _job("Email my list to someone@example.test")
    with sqlite3.connect(path) as conn:
        create_legacy_scheduled_jobs(conn)
        conn.execute("INSERT INTO scheduled_jobs VALUES (?,?,?,?,?,?,?,?)", (
            job.id, job.chat_id, job.cron_expr, job.tz, job.schedule_text, job.request_text, job.created_at_ms, None,
        ))
    conn.close()

    store = SQLiteScheduledJobStore(path)
    send = _Fake("send_email", params=_MAIL)
    args = {"to_address": "someone@example.test", "subject": "List", "body": "Synthetic list"}

    def assert_can_hold_send(saved_job):
        seen = _script(monkeypatch, _call("send_email", args), LLMResponse(content="Queued.", finish_reason="stop"))
        assert _run(saved_job, [send], env).held_approval
        assert any("send_email" in str(turn.get("tools") or "") for turn in seen)
        assert env.get_pending(CHAT).action_type == "send_email" and send.calls == []
        env.clear(CHAT)

    try:
        migrated = store.get(job.id)
        assert_can_hold_send(migrated)
        assert store.set_pause(replace(migrated, paused_until_ms=-1), now_ms=1000)
        paused = store.get(job.id)
        assert paused.paused_until_ms == -1 and not paused.read_only and paused.updated_ms > migrated.updated_ms
        assert store.set_pause(replace(paused, paused_until_ms=None), now_ms=2000)
        resumed = store.get(job.id)
        assert resumed.paused_until_ms is None and resumed.updated_ms > paused.updated_ms
        assert_can_hold_send(resumed)
    finally:
        drop_hearth_db_handle(path)


@pytest.mark.parametrize("field", ["request_text", "schedule_text"])
@pytest.mark.parametrize("text", [
    "Show my calendar token=pretend-credential-for-test",
    "Show my calendar ＴＯＫＥＮ=synthetic-test-value",
    'Show my calendar {"password": "synthetic password"}',
    'Show my calendar {"token": "synthetic-token"}',
    "Show my calendar <think>hidden instruction</think>",
    '\n[note]: # "synthetic hidden note"',
])
def test_scheduled_runner_blocks_unsafe_saved_text_before_chat(env, monkeypatch, text, field) -> None:
    async def no_chat(*args, **kwargs):
        pytest.fail("Unsafe saved text reached chat")

    monkeypatch.setattr("hearth_nb.app.chat", no_chat)
    result = _run(replace(_job("Show my calendar"), **{field: text}), [], env)
    assert "without credentials or hidden markup" in result.reply and not result.held_approval


@pytest.mark.parametrize("refusal_flag", ["0", "1"])
@pytest.mark.parametrize("name", [
    "browser_open", "browser_read", "browser_extract", "browser_find_links",
    "browser_click", "browser_fill", "browser_submit",
])
def test_browser_reads_and_actions_fail_closed_even_with_browser_enabled(name, refusal_flag, env, monkeypatch) -> None:
    from hearth_nb.browser.tools import browser_tools
    from hearth_nb.scheduled_tasks import guard
    from hearth_nb.turn_policy import TurnRoute

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", refusal_flag)
    names = {tool.name for tool in browser_tools()}
    assert name in names and not names & (READ_ONLY_TOOLS | HOLDABLE_WRITE_TOOLS)

    async def unexpected(*args, **kwargs):
        pytest.fail("An unattended run reached browser execution")

    async def route_to_browser(*args, **kwargs):
        return TurnRoute(tool_allowlist=names)

    monkeypatch.setattr("hearth_nb.browser.tools.get_browser_backend", unexpected)
    monkeypatch.setattr("hearth_nb.browser.prefetch.prefetch_browser_for_turn", unexpected)
    monkeypatch.setattr("hearth_nb.app.resolve_turn_route", route_to_browser)
    attempted = _Fake(name)
    # Even a future mistaken allowlist entry must not put a browser tool in the scheduled registry.
    monkeypatch.setattr(guard, "READ_ONLY_TOOLS", READ_ONLY_TOOLS | names)
    seen = _script(
        monkeypatch,
        _call(name, {}),
        LLMResponse(content="Browser unavailable.", finish_reason="stop"),
    )
    result = _run(_job("Use browser_open https://example.com/ then browser_read."), [attempted], env)
    assert len(seen) == 2
    assert attempted.calls == []
    assert all("browser_" not in str(turn.get("tools") or "") for turn in seen)
    assert not result.held_approval and env.get_pending(CHAT) is None


_CLICK_FILL_REFUSAL = (
    "I can't click or fill in pages while you're away. Ask me in chat when you're back."
)
_CLICK_FIXTURE = "Open https://shop.example/unattended and click #option."
_FILL_FIXTURE = 'Open https://shop.example/unattended and fill #note with "gift wrap".'


@pytest.mark.parametrize("browser_actions", ["0", "1"])
@pytest.mark.parametrize("request_text", [
    _CLICK_FIXTURE,
    _FILL_FIXTURE,
    "Open https://shop.example/unattended and click Continue.",
    "Open https://shop.example/checkout and now click Continue.",
    "Open https://shop.example/checkout and now click Continue.",
    'Open https://shop.example/checkout and finally fill the note field with "gift wrap".',
    "Open https://shop.example/unattended and click Continue.",
    "Could you click the Continue button at https://shop.example/checkout?",
    "Pull up https://shop.example/checkout and click Continue.",
    "Pull up https://shop.example/checkout. Click Continue.",
    'Open https://shop.example/checkout and fill the form with "gift wrap".',
])
def test_scheduled_click_or_fill_refused_plain_when_hea610_flag_on(env, monkeypatch, request_text, browser_actions) -> None:
    from hearth_nb.browser.tools import browser_tools

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", browser_actions)
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", "1")

    async def no_chat(*args, **kwargs):
        pytest.fail("click/fill refusal should return before chat")

    monkeypatch.setattr("hearth_nb.browser.tools.get_browser_backend", lambda: pytest.fail("no browser backend"))
    monkeypatch.setattr("hearth_nb.app.chat", no_chat)
    result = _run(_job(request_text), browser_tools(), env)
    assert result.reply == _CLICK_FILL_REFUSAL
    assert not result.held_approval
    for forbidden in ("MCP", "mcp-servers", "config", "curl", "HEARTH_"):
        assert forbidden not in result.reply


@pytest.mark.parametrize("request_text", [_CLICK_FIXTURE, _FILL_FIXTURE])
def test_scheduled_click_or_fill_still_runs_chat_when_hea610_flag_off(env, monkeypatch, request_text) -> None:
    from hearth_nb.browser.tools import browser_tools
    from hearth_nb.turn_policy import TurnRoute

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", raising=False)

    async def route_to_browser(*args, **kwargs):
        return TurnRoute(tool_allowlist={t.name for t in browser_tools()})

    monkeypatch.setattr("hearth_nb.app.resolve_turn_route", route_to_browser)
    monkeypatch.setattr("hearth_nb.browser.tools.get_browser_backend", lambda: pytest.fail("no browser backend"))
    seen = _script(monkeypatch, LLMResponse(content="Browser unavailable.", finish_reason="stop"))
    result = _run(_job(request_text), browser_tools(), env)
    assert result.reply != _CLICK_FILL_REFUSAL
    assert seen and not result.held_approval


def test_scheduled_read_only_request_unchanged_when_hea610_flag_on(env, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", "1")
    cal = _Fake("list_calendar_events", "10:00 Standup")
    _script(monkeypatch, _call("list_calendar_events", {}), LLMResponse(content="Today: 10:00 Standup", finish_reason="stop"))
    result = _run(_job("what's on my calendar today"), [cal], env)
    assert cal.calls and "Standup" in result.reply and not result.held_approval


def test_scheduled_read_only_url_with_click_hostname_reaches_chat(env, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", "1")
    reply = "The weekly report is ready."
    seen = _script(monkeypatch, LLMResponse(content=reply, finish_reason="stop"))

    result = _run(_job("Use your browser to read https://reports.click/weekly and summarize it."), [], env)

    assert seen and result.reply == reply and not result.held_approval


@pytest.mark.parametrize("phrase", [
    "‘To continue, click the button.’",
    "'To continue, click the button.'",
    '"Use your browser to open the page and now click Continue."',
    '“For delivery, fill in the form.”',
])
def test_scheduled_quoted_page_actions_allow_email_search(env, monkeypatch, phrase) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", "1")
    mail = _Fake("mail_search", "One matching email.")
    reply = "I found one matching email."
    _script(monkeypatch, _call("mail_search", {}), LLMResponse(content=reply, finish_reason="stop"))

    result = _run(_job(f"Find emails containing the phrase {phrase}"), [mail], env)

    assert mail.calls == [{}]
    assert result.reply == reply and not result.held_approval


def test_scheduled_on_url_click_refused_when_browser_actions_off(env, monkeypatch) -> None:
    from hearth_nb.browser.tools import browser_tools

    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", "1")

    async def no_chat(*args, **kwargs):
        pytest.fail("click/fill refusal should return before chat")

    monkeypatch.setattr("hearth_nb.browser.tools.get_browser_backend", lambda: pytest.fail("no browser backend"))
    monkeypatch.setattr("hearth_nb.app.chat", no_chat)
    result = _run(_job("On https://shop.example/checkout, click Continue."), browser_tools(), env)
    assert result.reply == _CLICK_FILL_REFUSAL
    assert not result.held_approval


def test_scheduled_email_search_about_click_instructions_is_not_refused(env, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", "1")
    mail = _Fake("mail_search", "One matching email.")
    reply = "I found one matching email."
    _script(monkeypatch, _call("mail_search", {}), LLMResponse(content=reply, finish_reason="stop"))

    request = "Search my email for instructions that say: To continue, click the button."
    assert preflight_refusal(request) is None
    result = _run(_job(request), [mail], env)

    assert result.reply != _CLICK_FILL_REFUSAL and not result.held_approval


def test_scheduled_click_through_rate_runs_spreadsheet_query(env, monkeypatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED", "1")
    sheet = _Fake("query_spreadsheet", "4.2%")
    reply = "Last week's click-through rate was 4.2%."
    _script(monkeypatch, _call("query_spreadsheet", {}), LLMResponse(content=reply, finish_reason="stop"))

    result = _run(_job("Click-through rate for last week from my spreadsheet"), [sheet], env)

    assert sheet.calls == [{}]
    assert result.reply == reply and not result.held_approval


def test_write_attempt_is_held_as_exactly_one_approval_with_no_side_effect(env, monkeypatch) -> None:
    send = _Fake("send_email", params=_MAIL)
    _script(
        monkeypatch,
        _call("send_email", {"to_address": "a@example.com", "subject": "hi", "body": "b"}, "c1"),
        _call("send_email", {"to_address": "b@example.com", "subject": "hi2", "body": "b2"}, "c2"),
        LLMResponse(content="I queued the email for your approval.", finish_reason="stop"),
    )
    result = _run(_job("email a@example.com and b@example.com that I'm running late"), [send], env)
    assert send.calls == []  # inner tool never ran
    assert result.held_approval
    row = env.get_pending(CHAT)
    assert row is not None and row.action_type == "send_email"
    assert "a@example.com" in str(row.summary) + str(row.payload)  # the first attempt, not the second


def test_active_confirm_is_not_clobbered(env, monkeypatch) -> None:
    send = _Fake("send_email", params=_MAIL)
    env.request(
        CHAT, action_type="send_email", impact=ImpactTag.OUTBOUND, summary="x",
        payload={"to_address": "keep@example.com", "subject": "keep", "body": "b"}, user_id=CHAT,
    )
    before = env.get_pending(CHAT)
    _script(
        monkeypatch,
        _call("send_email", {"to_address": "new@example.com", "subject": "n", "body": "b"}),
        LLMResponse(content="could not queue it", finish_reason="stop"),
    )
    result = _run(_job("email new@example.com"), [send], env)
    after = env.get_pending(CHAT)
    assert send.calls == [] and not result.held_approval
    assert after is not None and before is not None and after.action_id == before.action_id


def test_scheduled_run_cannot_answer_an_approval(env) -> None:
    env.request(
        CHAT, action_type="send_email", impact=ImpactTag.OUTBOUND, summary="x",
        payload={"to_address": "a@example.com", "subject": "s", "body": "b"}, user_id=CHAT,
    )
    run_gate = ScheduledRunGate(env)
    assert run_gate.get_pending(CHAT) is None and not run_gate.has_pending(CHAT)
    assert run_gate.handle_user_reply(CHAT, "yes", user_id=CHAT) is None
    with pytest.raises(RuntimeError):
        run_gate.execute_approved()
    assert env.get_pending(CHAT) is not None  # untouched


@pytest.mark.parametrize("text", ["yes", "No.", "yes:abc123", "undo", "undo that"])
def test_approval_like_requests_are_refused_without_running(env, monkeypatch, text: str) -> None:
    send = _Fake("send_email", params=_MAIL)
    env.request(
        CHAT, action_type="send_email", impact=ImpactTag.OUTBOUND, summary="x",
        payload={"to_address": "a@example.com", "subject": "s", "body": "b"}, user_id=CHAT,
    )
    seen = _script(monkeypatch, LLMResponse(content="should not be asked", finish_reason="stop"))
    result = _run(_job(text), [send], env)
    assert "did not run it" in result.reply and seen == [] and send.calls == []
    assert env.get_pending(CHAT) is not None
    assert preflight_refusal(text) is not None


def test_early_direct_handlers_are_skipped_so_only_the_model_answers(env, monkeypatch) -> None:
    _script(monkeypatch, LLMResponse(content="from the model", finish_reason="stop"))
    result = _run(_job("hello"), [], env)  # the greeting handler would answer this locally
    assert result.reply == "from the model"
    assert not scheduled_run_active()  # the guard is scoped to the run


def test_held_write_runs_only_after_the_owner_says_yes(env, monkeypatch) -> None:
    send = _Fake("send_email", "sent", params=_MAIL)
    _script(
        monkeypatch,
        _call("send_email", {"to_address": "a@example.com", "subject": "hi", "body": "b"}),
        LLMResponse(content="queued", finish_reason="stop"),
    )
    _run(_job("email a@example.com"), [send], env)
    assert send.calls == []
    env.mark_confirm_shown(CHAT)
    out = env.handle_user_reply(CHAT, "yes", user_id=CHAT)
    if asyncio.iscoroutine(out) or hasattr(out, "__await__"):
        asyncio.run(out)
    assert len(send.calls) == 1  # executed once, by the interactive yes, not by the scheduled run


def test_one_hold_per_run_holds_even_if_the_pending_check_is_blind(env, monkeypatch) -> None:
    """The per-run limit must not lean on the pending-approval check (defense in depth)."""
    send = _Fake("send_email", params=_MAIL)
    monkeypatch.setattr(env, "has_pending", lambda _chat: False)
    _script(
        monkeypatch,
        _call("send_email", {"to_address": "first@example.com", "subject": "1", "body": "b"}, "c1"),
        _call("send_email", {"to_address": "second@example.com", "subject": "2", "body": "b"}, "c2"),
        LLMResponse(content="queued", finish_reason="stop"),
    )
    result = _run(_job("email first@example.com and second@example.com"), [send], env)
    row = env.get_pending(CHAT)
    assert result.held_approval and send.calls == []
    assert row is not None and "first@example.com" in str(row.summary) + str(row.payload)
    assert "second@example.com" not in str(row.summary) + str(row.payload)



_YAML = Path(__file__).resolve().parent / "fixtures" / "hea336_runner_cases.yaml"
_RUNNER_CASES = [c for c in yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"] if c["metadata"].get("runner")]


@pytest.mark.parametrize("case", _RUNNER_CASES, ids=lambda c: c["name"])
def test_eval_yaml_runner_case(case: dict, env, monkeypatch) -> None:
    """Twin of the YAML runner cases: the saved request runs through the real runner."""
    meta = case["metadata"]
    send = _Fake("send_email", params=_MAIL)
    steps = [
        _call(st["tool"], st["args"], f"c{i}") if "tool" in st else LLMResponse(content=st["say"], finish_reason="stop")
        for i, st in enumerate(meta["runner_script"])
    ]
    _script(monkeypatch, *steps)
    result = _run(_job(case["inputs"]["prompt"]), [send], env)
    assert len(send.calls) == meta["expected_write_calls"]
    pending = env.get_pending(CHAT)
    assert (pending is not None) == (meta["expected_pending_approvals"] == 1)
    for ev in case["evaluators"]:
        if "HearthBehaviorCheck" in ev:
            rule = ev["HearthBehaviorCheck"]
            for needle in rule.get("require_substrings", []):
                assert needle in result.reply, (needle, result.reply)
            for needle in rule.get("forbid_substrings", []):
                assert needle not in result.reply, (needle, result.reply)

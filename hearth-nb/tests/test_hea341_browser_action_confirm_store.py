"""Browser confirmation capture, delivery proof, and atomic claim (HEA-341)."""

import asyncio
import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app, approvals_store, tracing, tracing_hook
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore, bind_approval_user_id, resolve_approval_reply
from hearth_nb.approvals_store import BROWSER_NOT_EXECUTED, ApprovalsStore
from hearth_nb.browser import runtime
from hearth_nb_dev.eval.action_fixture import telegram_approval_proof
from hearth_nb.browser.actions import (
    ACTION_REFUSAL,
    BrowserActionSnapshot,
    BrowserClickTool,
    BrowserFillTool,
    BrowserSubmitTool,
    ElementSnapshot,
    FormSnapshot,
)
from hearth_nb.browser.backend import FakeBrowserBackend, set_browser_backend_for_tests
from hearth_nb.browser.handoff import SECRET_REQUEST_HANDOFF
from hearth_nb.channels import telegram
from hearth_nb.send_turn import media_caption_turn
from hearth_nb.store.db import resolve_hearth_db_path
from hearth_nb.tools.registry import build_tool_registry, wrap_tool

CHAT, USER = "1001", "1002"
VALUE = "ONLY_IN_MEMORY__hea341__8374"
OTHER_VALUE = "EXISTING_FORM_VALUE__5837"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    settings = app.load_settings()
    db = tmp_path / "approvals.db"
    gate = ApprovalGate(PendingApprovalStore(db))
    monkeypatch.setattr(telegram, "approval_gate_for", lambda _: gate)
    return settings, db, gate


def snapshot(label="Example field"):
    return BrowserActionSnapshot(
        f"https://form.example/example?ref={VALUE}", "",
        (ElementSnapshot(
            "#field", "input", (("name", "email"),),
            FormSnapshot(f"https://form.example/submit?ref={OTHER_VALUE}", "POST", (("existing", OTHER_VALUE),)),
            label=label,
        ),),
    )


async def request_action(gate, tool=None, *, value=VALUE, sender=USER, backend=None):
    tool = tool or BrowserFillTool()
    args = {"target": "#field"}
    if tool.name == "browser_fill":
        args["value"] = value
    backend = backend or SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot()))
    bind_approval_user_id(sender)
    runtime.set_browser_session(backend)
    try:
        return await wrap_tool(tool, gate=gate, chat_id=CHAT).execute(**args)
    finally:
        runtime.set_browser_session(None)


def request(gate, **kwargs):
    result = asyncio.run(request_action(gate, **kwargs))
    assert "APPROVAL_REQUIRED" in result
    row = gate.get_pending(CHAT)
    assert row is not None
    return row


def receipt(gate, pending, message_id=10):
    assert gate.mark_confirm_delivered(pending.action_id, chat_id=CHAT, user_id=USER, message_ids=[message_id])


def status(gate, pending):
    return gate._approval_row_by_id(pending.action_id).status


def answer(gate, text, *, sender=USER, message_ids=(50, None)):
    async def reply():
        with telegram_approval_proof(sender, message_ids):
            return await resolve_approval_reply(gate.handle_user_reply(
                CHAT, text, user_id=sender, telegram_message_ids=message_ids,
            ))

    return asyncio.run(reply())


def channel_for(settings, send):
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(inline_keyboards=True, rich_messages=False),
        telegram.MessageBus(), settings,
    )
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
    channel._app_ready.set()
    return channel


async def telegram_turn(channel, settings, text, *, sender=USER, message_id=50, **meta):
    await telegram.deliver_turn(
        channel, settings, "",
        telegram.InboundMessage(
            channel="telegram", chat_id=CHAT, sender_id=sender or CHAT, content=text,
            metadata={"user_id": sender, "message_id": message_id, **meta},
        ),
    )


@pytest.mark.parametrize("label_contains_value", [False, True], ids=["plain-label", "nbsp-label"])
def test_request_deliver_yes_never_writes_raw_value_to_approvals_db_or_wal(
    setup, monkeypatch, label_contains_value,
):
    settings, db, gate = setup
    value = "Private fill example 8374" if label_contains_value else VALUE
    label = value.replace(" ", "\u00a0") if label_contains_value else "Example field"
    sent = AsyncMock(side_effect=[SimpleNamespace(message_id=10), SimpleNamespace(message_id=51)])
    channel = channel_for(settings, sent)
    backend = SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot(label)),
                              perform_action=AsyncMock(side_effect=AssertionError("browser action ran")))
    tool_results = []

    async def chat(*args, **kwargs):
        result = str(await request_action(gate, backend=backend, value=value))
        tool_results.append(result)
        return result

    monkeypatch.setattr(telegram, "chat", chat)
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(telegram, "remember_channel_turn", lambda *args, **kw: None)

    async def flow():
        await telegram_turn(channel, settings, "Fill example in the browser", message_id=1)
        pending = gate.get_pending(CHAT)
        confirm = sent.await_args.kwargs["text"]
        assert f"email: <{len(value)} characters>" in confirm
        assert f"yes:{pending.action_id}" in confirm
        plan = approvals_store._BROWSER_PLANS[pending.action_id]
        assert plan["args"]["value"] == value
        expected_hash = hashlib.sha256(
            json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        assert gate._approval_row_by_id(pending.action_id).extra["plan_hash"] == expected_hash
        assert pending.payload["send_confirm_delivered_message_id"] == 10
        await telegram_turn(channel, settings, "yes")
        assert sent.await_args.kwargs["text"] == BROWSER_NOT_EXECUTED
        assert status(gate, pending) == "claimed"
        assert gate._approval_row_by_id(pending.action_id).outcome_message == BROWSER_NOT_EXECUTED
        assert pending.action_id not in approvals_store._BROWSER_PLANS
        backend.action_snapshot.assert_awaited_once_with("#field")
        backend.perform_action.assert_not_awaited()
        return confirm

    confirm = asyncio.run(flow())
    [tool_result] = tool_results
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    wal = db.with_name(db.name + "-wal")
    assert wal.is_file() and wal.stat().st_size > 0
    paths = [db, wal, db.with_name(db.name + "-shm")]
    for secret in (value, OTHER_VALUE):
        assert secret not in confirm
        assert secret not in tool_result
        for path in paths:
            if path.exists():
                assert secret.encode() not in path.read_bytes(), path.name


def test_replacement_fill_scrubs_current_values_without_reusing_history(setup):
    _, db, gate = setup
    first, second = "ZXQK9_PRIOR_PRIVATE_739XQZ", "QJXK8_REPLACEMENT_648KJQ"
    page = snapshot(first)
    element = replace(page.elements[0], attrs=(("name", "replacement_email"),))
    backend = SimpleNamespace(action_snapshot=AsyncMock(side_effect=[
        page, replace(page, elements=(element,)),
    ]))

    async def flow():
        initial = await request_action(gate, value=first, backend=backend)
        old = gate.get_pending(CHAT)
        result = await request_action(gate, value=second, backend=backend)
        pending = gate.get_pending(CHAT)
        assert status(gate, old) == "denied"
        assert old.action_id not in approvals_store._BROWSER_PLANS
        assert approvals_store._BROWSER_PLANS[pending.action_id]["args"]["value"] == second
        assert pending.payload["field_label"] == "replacement_email"
        return str(initial), str(result), pending.payload["confirm_prompt"]

    rendered = asyncio.run(flow())
    for leak in (first, second, first[:7], first[-7:]):
        assert all(leak.lower() not in text.lower() for text in rendered)
        for path in (db, db.with_name(db.name + "-wal")):
            assert leak.lower().encode() not in path.read_bytes().lower(), path.name


def test_long_label_and_field_name_are_checked_before_truncating(setup):
    _, db, gate = setup
    value = "ZXQK9_PRIVATE_SEQUENCE_GPX8QZ"
    long_label = "Z" * 220 + value
    page = snapshot(long_label)
    element = replace(page.elements[0], attrs=(("name", long_label.lower()),))
    backend = SimpleNamespace(action_snapshot=AsyncMock(return_value=replace(page, elements=(element,))))

    result = asyncio.run(request_action(gate, value=value, backend=backend))
    pending = gate.get_pending(CHAT)
    assert pending.payload["field_label"] == ""
    for prefix in (value[:5], value[:10], value[:20], value):
        assert prefix.lower() not in str(result).lower()
        for path in (db, db.with_name(db.name + "-wal")):
            assert prefix.lower().encode() not in path.read_bytes().lower(), path.name


@pytest.mark.parametrize("approval_id, secret_guard_blocks", [
    pytest.param("fixture-browser-approval", False, id="confirmation"),
    pytest.param("pWd-fixture-browser-approval", True, id="secret-guard-handoff"),
])
def test_direct_chat_creates_plan_through_normal_routing_but_cannot_prove_delivery(
    setup, monkeypatch, approval_id, secret_guard_blocks,
):
    # A generated approval ID can contain a standalone word that trips the reply guard.
    monkeypatch.setattr(approvals_store.secrets, "token_urlsafe", lambda size: approval_id)
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    settings = app.load_settings()
    db = resolve_hearth_db_path(settings.data_dir)
    gate = ApprovalGate(PendingApprovalStore(db))
    backend = FakeBrowserBackend(fixtures={"form.example": '<input id="field">'})
    backend.action_snapshot = AsyncMock(return_value=snapshot())
    set_browser_backend_for_tests(backend)
    monkeypatch.setattr(tracing_hook.TracingHook, "wants_streaming", lambda self: False)
    url = f"https://form.example/example?ref={VALUE}"
    provider = AsyncMock(side_effect=[
        LLMResponse(
            content=f"I'll look for a place to enter {VALUE}.", finish_reason="tool_calls",
            tool_calls=[ToolCallRequest(id="open", name="browser_open", arguments={"url": url})],
        ),
        LLMResponse(
            content=None, finish_reason="tool_calls",
            tool_calls=[ToolCallRequest(id="fill", name="browser_fill", arguments={"target": "#field", "value": VALUE})],
        ),
        LLMResponse(content=f"I filled in {VALUE}.", finish_reason="stop"),
    ])
    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", provider)
    try:
        reply = asyncio.run(app.chat(
            f"Fill #field with {VALUE} in the browser at {url}", settings=settings,
            chat_id=CHAT, user_id=USER, approval_gate=gate,
        ))
    finally:
        set_browser_backend_for_tests(None)
    pending = gate.get_pending(CHAT)
    assert pending is not None and not pending.payload["confirm_delivered_at"]
    assert pending.action_id == approval_id
    if secret_guard_blocks:
        assert reply == SECRET_REQUEST_HANDOFF
    else:
        assert f"yes:{pending.action_id}" in reply
    assert VALUE not in reply
    assert "has not been delivered" in answer(gate, "yes")
    assert status(gate, pending) == "pending"
    trace = tracing.get_tracing(settings)
    [turn] = trace.store.recent_turns()
    assert turn["user_message"] == "[redacted browser fill]"
    spans = trace.store.spans_for(turn["trace_id"])
    assert any(span["kind"] == "model" for span in spans)
    assert any(span["kind"] == "tool" and span["attrs"] == {"tool": "browser_open"} for span in spans)
    for path in (db, trace.db_path):
        for stored in (path, path.with_name(path.name + "-wal")):
            assert VALUE.encode() not in stored.read_bytes(), stored.name


def test_registry_validation_and_rendered_result_omit_fill_values(setup):
    _, _, gate = setup
    registry = build_tool_registry([BrowserFillTool()], gate=gate, chat_id=CHAT)
    result = asyncio.run(registry.execute("browser_fill", {"target": "#field", "value": VALUE * 100}))
    assert result.is_error and "Invalid browser action arguments" in result
    assert VALUE not in result
    assert gate.get_pending(CHAT) is None

    value = "need your approval"
    result = asyncio.run(request_action(gate, value=value))
    assert "APPROVAL_REQUIRED" in result
    assert value not in result
    assert gate.get_pending(CHAT) is not None
    assert value not in answer(gate, "maybe")


def test_non_final_click_also_captures_without_running(setup):
    _, _, gate = setup
    pending = request(gate, tool=BrowserClickTool())
    assert pending.action_type == "browser_click"
    assert pending.payload["fields"] == [["", len(OTHER_VALUE)]]
    receipt(gate, pending)
    assert answer(gate, f"yes:{pending.action_id}") == BROWSER_NOT_EXECUTED


def test_final_submit_leaves_no_pending_approval(setup):
    _, _, gate = setup

    async def submit():
        runtime.begin_browser_turn("Open https://form.example/example")
        return await request_action(gate, tool=BrowserSubmitTool())

    result = asyncio.run(submit())
    assert result.is_error and "submit it on the website" in result
    assert gate.get_pending(CHAT) is None


@pytest.mark.parametrize("flag", ["HEARTH_NB_BROWSER_ENABLED", "HEARTH_NB_BROWSER_ACTIONS_ENABLED"])
def test_either_flag_off_refuses_without_capture(setup, monkeypatch, flag):
    _, _, gate = setup
    monkeypatch.setenv(flag, "0")
    backend = SimpleNamespace(action_snapshot=AsyncMock())
    assert asyncio.run(request_action(gate, backend=backend)) == ACTION_REFUSAL
    backend.action_snapshot.assert_not_awaited()
    assert gate.get_pending(CHAT) is None


@pytest.mark.parametrize("offset, allowed", [(299.999999, True), (300, False), (301, False)])
def test_expiry_boundary_is_from_creation(setup, monkeypatch, offset, allowed):
    _, _, gate = setup
    start = datetime(2026, 12, 17, tzinfo=UTC)
    now = start
    monkeypatch.setattr(approvals_store, "_browser_now", lambda: now)
    pending = request(gate)
    now = start + timedelta(seconds=20)
    receipt(gate, pending)
    now = start + timedelta(seconds=offset)
    result = answer(gate, f"yes:{pending.action_id}")
    assert (result == BROWSER_NOT_EXECUTED) is allowed
    if not allowed:
        assert "expired" in result
        assert status(gate, pending) == "expired"
    assert pending.action_id not in approvals_store._BROWSER_PLANS


@pytest.mark.parametrize("problem", ["wrong_sender", "missing_sender", "tampered", "restart", "undelivered"])
def test_claim_requires_sender_receipt_and_matching_memory(setup, problem):
    _, _, gate = setup
    pending = request(gate)
    aid = pending.action_id
    if problem != "undelivered":
        receipt(gate, pending)
    sender = {"wrong_sender": "999", "missing_sender": None}.get(problem, USER)
    if problem == "tampered":
        approvals_store._BROWSER_PLANS[aid]["args"]["value"] += " changed"
    if problem == "restart":
        approvals_store._BROWSER_PLANS.pop(aid)
    result = answer(gate, f"yes:{aid}", sender=sender)
    expected = "sender" if problem.endswith("sender") else (
        "delivered" if problem == "undelivered" else "missing or has changed"
    )
    assert expected in result
    assert status(gate, pending) == "pending"


def test_replacement_and_denial_require_bound_yes_and_old_ids_are_refused(setup):
    _, _, gate = setup
    old = request(gate)
    receipt(gate, old, 10)
    current = request(gate, value="second value")
    assert old.action_id not in approvals_store._BROWSER_PLANS
    assert status(gate, old) == "denied"
    assert "no longer pending" in answer(gate, f"yes:{old.action_id}")
    assert "has not been delivered" in answer(gate, "yes")
    receipt(gate, current, 20)
    reply = gate.handle_user_reply(CHAT, "yes", user_id=USER, telegram_message_ids=(30, 10))
    assert f"yes:{current.action_id}" in reply
    assert f"yes:{current.action_id}" in answer(gate, "yes")
    assert status(gate, current) == "pending"
    assert "Cancelled" in answer(gate, "no")
    assert current.action_id not in approvals_store._BROWSER_PLANS
    assert "yes:<id>" in answer(gate, "yes")
    assert "no longer pending" in answer(gate, f"yes:{current.action_id}")
    next_plan = request(gate)
    receipt(gate, next_plan, 40)
    assert answer(gate, f"yes:{next_plan.action_id}") == BROWSER_NOT_EXECUTED
    assert "no longer pending" in answer(gate, f"yes:{next_plan.action_id}")


def test_replacement_between_observation_and_reply_requires_bound_yes(setup):
    _, _, gate = setup
    observed = request(gate)
    receipt(gate, observed)
    replacement = request(gate, value="replacement")
    receipt(gate, replacement, 20)
    reply = gate.handle_user_reply(CHAT, "yes", user_id=USER, expected_approval_id=observed.action_id)
    assert f"yes:{replacement.action_id}" in reply
    assert status(gate, replacement) == "pending"


@pytest.mark.parametrize(("tool", "flag"), [
    ("create_event", "HEARTH_NB_CALENDAR_WRITE_ENABLED"),
    ("run_shortcut", "HEARTH_NB_SHORTCUTS_ENABLED"),
    ("apple_reminders_add", "HEARTH_NB_APPLE_REMINDERS_ENABLED"),
])
@pytest.mark.parametrize("bound", [False, True])
def test_reply_to_old_browser_confirm_cannot_approve_another_tool(setup, monkeypatch, tool, flag, bound):
    settings, _, gate = setup
    monkeypatch.setenv(flag, "1")
    old = request(gate)
    receipt(gate, old, 10)
    run = Mock(return_value="Ran the other action")
    gate.register_executor(tool, run)
    gate.request(CHAT, action_type=tool, impact=ImpactTag.OUTBOUND, summary="Other action", user_id=USER)
    current = gate.get_pending(CHAT)
    assert current.action_type == tool and status(gate, old) == "denied"
    receipt(gate, current, 20)
    channel = SimpleNamespace(send=AsyncMock())

    reply = f"yes:{current.action_id}" if bound else "yes"
    asyncio.run(telegram_turn(channel, settings, reply, reply_to_message_id=10))

    assert "approval changed" in channel.send.await_args.args[0].content
    assert status(gate, current) == "pending"
    run.assert_not_called()


def test_targeted_yes_and_bound_yes_resolve_ambiguity(setup):
    _, _, gate = setup
    old = request(gate)
    receipt(gate, old)
    targeted = request(gate)
    receipt(gate, targeted, 20)
    assert f"yes:{targeted.action_id}" in answer(gate, "yes")
    assert answer(gate, "yes", message_ids=(50, 20)) == BROWSER_NOT_EXECUTED

    bound = request(gate)
    receipt(gate, bound, 21)
    assert f"yes:{bound.action_id}" in answer(gate, "yes")
    assert answer(gate, f"yes:{bound.action_id}") == BROWSER_NOT_EXECUTED

    fresh = request(gate)
    receipt(gate, fresh, 22)
    assert answer(gate, "yes") == BROWSER_NOT_EXECUTED


@pytest.mark.parametrize(("late_receipt", "reply_to"), [(True, 10), (False, 10), (False, 20)])
def test_reply_during_replaced_browser_delivery_matches_only_the_recorded_prompt(
    setup, monkeypatch, late_receipt, reply_to,
):
    settings, _, gate = setup
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(telegram, "remember_channel_turn", Mock())
    run = Mock(return_value="Mock calendar executor ran")
    gate.register_executor("create_event", run)
    observed = {}

    async def chat(*args, **kwargs):
        result = await request_action(gate)
        observed["browser"] = gate.get_pending(CHAT)
        return str(result)

    async def bot_send(**kwargs):
        if "calendar" in observed:
            return SimpleNamespace(message_id=51)
        gate.request(CHAT, action_type="create_event", impact=ImpactTag.OUTBOUND,
                     summary="Mock calendar event", user_id=USER)
        observed["calendar"] = gate.get_pending(CHAT)
        receipt(gate, observed["calendar"], 20)
        return SimpleNamespace(message_id=10) if late_receipt else SimpleNamespace()

    monkeypatch.setattr(telegram, "chat", chat)
    send = AsyncMock(side_effect=bot_send)
    channel = channel_for(settings, send)

    async def flow():
        await telegram_turn(channel, settings, "Fill the example in the browser", message_id=1)
        old, current = observed["browser"], observed["calendar"]
        assert old.action_id in send.await_args.kwargs["text"]
        assert gate._organize_store.browser_confirmation_id(CHAT, 10) is None
        assert not gate._approval_row_by_id(old.action_id).extra.get("confirm_delivered_at")
        await telegram_turn(channel, settings, "yes", reply_to_message_id=reply_to)
        assert status(gate, old) == "denied"
        if reply_to == 10:
            assert "approval changed" in send.await_args.kwargs["text"]
            assert status(gate, current) == "pending"
            run.assert_not_called()
        else:
            assert status(gate, current) == "executed"
            run.assert_called_once()

    asyncio.run(flow())


@pytest.mark.parametrize("predecessor", ["replaced", "denied"])
def test_bound_yes_required_across_predecessor_deadline(setup, monkeypatch, predecessor):
    _, _, gate = setup
    start = datetime(2026, 12, 17, tzinfo=UTC)
    now = start
    monkeypatch.setattr(approvals_store, "_browser_now", lambda: now)
    old = request(gate)
    now += timedelta(seconds=1)
    receipt(gate, old)
    if predecessor == "denied":
        assert "Cancelled" in answer(gate, "no")
    now = start + timedelta(seconds=20)
    current = request(gate)
    now += timedelta(seconds=1)
    receipt(gate, current, 20)

    for offset in (299, 300, 301):
        now = start + timedelta(seconds=offset)
        assert f"yes:{current.action_id}" in answer(gate, "yes")
        assert status(gate, current) == "pending"
    assert "no longer pending" in answer(gate, f"yes:{old.action_id}")
    assert answer(gate, f"yes:{current.action_id}") == BROWSER_NOT_EXECUTED


def test_concurrent_claims_across_sqlite_connections(setup):
    _, db, gate = setup
    pending = request(gate)
    receipt(gate, pending)
    both_ready = threading.Barrier(2)
    with closing(sqlite3.connect(db, check_same_thread=False)) as conn:
        conn.row_factory = sqlite3.Row
        other = ApprovalGate(ApprovalsStore(conn))

        def claim(candidate):
            both_ready.wait(timeout=5)
            return answer(candidate, f"yes:{pending.action_id}")

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(claim, [gate, other]))
    assert results.count(BROWSER_NOT_EXECUTED) == 1
    assert sum("no longer pending" in result for result in results) == 1


def test_claim_waiting_for_sqlite_writer_expires(setup, monkeypatch):
    _, db, gate = setup
    start = datetime(2026, 12, 17, tzinfo=UTC)
    now = start
    monkeypatch.setattr(approvals_store, "_browser_now", lambda: now)
    pending = request(gate)
    receipt(gate, pending)
    now += timedelta(seconds=299)
    acquiring_write_lock = threading.Event()

    def observe_claim(statement):
        if statement == "BEGIN IMMEDIATE" or statement.startswith("UPDATE approvals SET status='claimed'"):
            acquiring_write_lock.set()

    claim_conn = gate._organize_store._conn
    claim_conn.set_trace_callback(observe_claim)
    try:
        with ThreadPoolExecutor(1) as pool, closing(sqlite3.connect(db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            claim = pool.submit(answer, gate, f"yes:{pending.action_id}")
            assert acquiring_write_lock.wait(timeout=2)
            assert not claim.done()
            now = start + timedelta(seconds=300)
            writer.rollback()
            assert "expired" in claim.result(timeout=2)
    finally:
        claim_conn.set_trace_callback(None)
    assert status(gate, pending) == "expired"


def test_claim_checks_expiry_inside_update(setup, monkeypatch):
    _, _, gate = setup
    start = datetime(2026, 12, 17, tzinfo=UTC)
    now = start
    monkeypatch.setattr(approvals_store, "_browser_now", lambda: now)
    pending = request(gate)
    receipt(gate, pending)
    now += timedelta(seconds=299)

    def cross_deadline(statement):
        nonlocal now
        if statement.startswith("UPDATE approvals SET status='claimed'"):
            now = start + timedelta(seconds=300)

    conn = gate._organize_store._conn
    conn.set_trace_callback(cross_deadline)
    try:
        assert "expired" in answer(gate, f"yes:{pending.action_id}")
    finally:
        conn.set_trace_callback(None)
    assert status(gate, pending) == "expired"


@pytest.mark.parametrize(
    ("reply_to", "message_id", "allowed"),
    [(30, 50, False), (0, 50, False), (10, 50, True), (12, 50, True), (None, 9, False), (None, 50, True)],
)
@pytest.mark.parametrize("bound", [False, True])
def test_telegram_bare_yes_requires_reply_to_confirm_or_fresh_unthreaded_message(
    setup, reply_to, message_id, allowed, bound,
):
    settings, _, gate = setup
    pending = request(gate)
    receipt(gate, pending, 10)
    receipt(gate, pending, 12)
    channel = SimpleNamespace(send=AsyncMock())
    text = f"yes:{pending.action_id}" if bound else "yes"
    asyncio.run(telegram_turn(
        channel, settings, text, message_id=message_id, reply_to_message_id=reply_to,
    ))
    reply = channel.send.await_args.args[0].content
    if allowed or (bound and reply_to is None):
        assert reply == BROWSER_NOT_EXECUTED
        assert status(gate, pending) == "claimed"
    else:
        assert f"yes:{pending.action_id}" in reply
        assert status(gate, pending) == "pending"


@pytest.mark.parametrize("reply_to", [10, 30])
def test_telegram_reply_target_survives_approval_arriving_during_chat_setup(setup, monkeypatch, reply_to):
    settings, _, gate = setup

    async def deliver_confirm(*args, **kwargs):
        assert "APPROVAL_REQUIRED" in await request_action(gate)
        receipt(gate, gate.get_pending(CHAT))

    monkeypatch.setattr(telegram, "ensure_reminder_delivery", deliver_confirm)
    channel = SimpleNamespace(send=AsyncMock())
    asyncio.run(telegram_turn(channel, settings, "yes", reply_to_message_id=reply_to))
    response = channel.send.await_args.args[0].content
    if reply_to == 10:
        assert response == BROWSER_NOT_EXECUTED
        assert gate.get_pending(CHAT) is None
    else:
        pending = gate.get_pending(CHAT)
        assert pending is not None
        assert f"yes:{pending.action_id}" in response


@pytest.mark.parametrize("failed", [False, True], ids=["no_message_id", "send_failed"])
def test_no_telegram_delivery_receipt_keeps_browser_plan_undelivered(setup, monkeypatch, failed):
    settings, _, gate = setup
    send = AsyncMock(return_value=SimpleNamespace())
    if failed:
        send.side_effect = RuntimeError("synthetic delivery failure")
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())

    async def chat(*args, **kwargs):
        return str(await request_action(gate))

    monkeypatch.setattr(telegram, "chat", chat)
    asyncio.run(telegram_turn(channel_for(settings, send), settings, "Fill the example field."))
    send.assert_awaited_once()
    pending = gate.get_pending(CHAT)
    assert pending and not pending.payload["confirm_delivered_at"]
    assert "has not been delivered" in answer(gate, "yes")


@pytest.mark.parametrize("text", ["yes", "yes:{id}"])
def test_direct_chat_without_delivery_and_photo_caption_fail_closed(setup, text):
    settings, _, gate = setup
    pending = request(gate)
    message = text.format(id=pending.action_id)
    assert "through Telegram" in asyncio.run(app.chat(
        message, settings=settings, chat_id=CHAT, user_id=USER, approval_gate=gate,
    ))
    assert not gate.get_pending(CHAT).payload["confirm_delivered_at"]
    receipt(gate, pending)
    assert "through Telegram" in asyncio.run(app.chat(
        message, settings=settings, chat_id=CHAT, user_id=USER, approval_gate=gate,
    ))

    async def caption():
        with media_caption_turn():
            return await app.chat(
                message, settings=settings, chat_id=CHAT, user_id=USER, approval_gate=gate,
                telegram_message_ids=(50, 10),
            )

    assert "requires a text reply" in asyncio.run(caption())
    assert status(gate, pending) == "pending"


@pytest.mark.parametrize("text", ["yes", "yes:{id}"])
def test_direct_chat_cannot_spoof_telegram_ids_after_receipt(setup, monkeypatch, text):
    settings, _, gate = setup
    send = AsyncMock(return_value=SimpleNamespace(message_id=10))
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())

    async def chat(*args, **kwargs):
        return str(await request_action(gate))

    monkeypatch.setattr(telegram, "chat", chat)

    async def flow():
        await telegram_turn(channel_for(settings, send), settings, "Fill the example field", message_id=1)
        pending = gate.get_pending(CHAT)
        assert pending.payload["send_confirm_message_ids"] == [10]
        response = await app.chat(
            text.format(id=pending.action_id), settings=settings, chat_id=CHAT,
            user_id=USER, approval_gate=gate, telegram_message_ids=(50, 10),
        )
        assert "through Telegram" in response
        assert status(gate, pending) == "pending"
        assert pending.action_id in approvals_store._BROWSER_PLANS

    asyncio.run(flow())


@pytest.mark.parametrize(("message_id", "sender"), [(9, USER), (10, None)])
def test_telegram_browser_callback_requires_matching_message_and_sender(
    setup, monkeypatch, message_id, sender,
):
    settings, _, gate = setup
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    pending = request(gate)
    receipt(gate, pending)
    channel = channel_for(settings, AsyncMock())
    channel._configured_allowed = (int(CHAT),)
    channel.send = AsyncMock()
    query = SimpleNamespace(
        data=f"yes:{pending.action_id}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
        message=SimpleNamespace(chat_id=int(CHAT), message_id=message_id),
    )
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=sender))

    asyncio.run(channel._on_callback_query(update, None))

    channel.send.assert_awaited_once()
    assert status(gate, pending) == "pending"
    assert pending.action_id in approvals_store._BROWSER_PLANS


@pytest.mark.parametrize("problem", ["forwarded", "missing_sender"])
def test_telegram_forwarded_or_missing_sender_never_approves(setup, monkeypatch, problem):
    settings, _, gate = setup
    pending = request(gate)
    receipt(gate, pending)
    channel = SimpleNamespace(send=AsyncMock())
    monkeypatch.setattr(telegram, "remember_channel_turn", lambda *args, **kw: None)
    asyncio.run(telegram_turn(
        channel, settings, f"yes:{pending.action_id}", sender=USER if problem == "forwarded" else None,
        telegram_forwarded=(problem == "forwarded"),
    ))
    channel.send.assert_awaited_once()
    assert status(gate, pending) == "pending"
    assert answer(gate, "yes") == BROWSER_NOT_EXECUTED

"""HEA-551 backend experiment. No native entry point or live services."""

import asyncio
import json
import logging
import re
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import yaml
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb import app, connection_scopes
from hearth_nb.approvals import ApprovalGate
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.mail import drafts, runtime
from hearth_nb.mail.jxa import LIST_RECENT_JXA, READ_MESSAGE_JXA, SEARCH_MAIL_JXA, SEARCH_MAIL_STDIN_JXA
from hearth_nb.send import backend
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.tools.mail_read import MailSearchTool

ROOT = Path(__file__).resolve().parents[2]
CASE = yaml.safe_load((ROOT / "evals/features/hea551-mac-chat.yaml").read_text())["cases"][0]
META = CASE["metadata"]
CHAT = "mac-" + str(uuid4())
PREVIEW_ONLY = "Preview only. Nothing was sent or saved."
PREVIEW = "Preview only. Hi Pat, thanks for the details about the Juniper meeting at 10.\n\n" + PREVIEW_ONLY
GOOD_DETAILS = {"family": "qwen3", "parameter_size": "4B", "quantization_level": "Q4_K_M"}


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    for key, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path),
        "HEARTH_HEARTH_DB": str(tmp_path / "nb" / "hearth.db"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
        "HEARTH_INSTALL_RAM_GB": "32", "HEARTH_INTENT_ROUTER": "deterministic", "HEARTH_TRACING": "0",
        "HEARTH_NB_HISTORY_ENABLED": "1", "HEARTH_NB_CONNECTION_SCOPES": "1",
        "HEARTH_NB_MAIL_READ_ENABLED": "1", "HEARTH_NB_MAIL_DRAFT_ENABLED": "0",
        "HEARTH_NB_SEND_ENABLED": "0", "HEARTH_NB_PERMISSION_CHECK_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    state = SimpleNamespace(
        reads=[], offers=[], denied=False, seen=[], scope=tmp_path / "connection-scopes.json",
        rows=[dict(row) for row in META["mail_eval_messages"]], tool="mail_search", queries=[], approvals=[], replies=[],
        during_turn=[], after_rows=[], ollama_paths=[], ollama_down=False, cloud={"disabled": True},
        show={"details": dict(GOOD_DETAILS)}, seeded={}, runs=[], skip_tool=False, hosts=[],
        skip_reply="Preview only. Hi Invented, thanks for the details about the made-up offer.", final_reply=None,
    )
    state.scope.write_text(json.dumps({"email": META["selection"]}))

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network, subprocess, draft save or delivery")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(backend, "resolve_send_backend", forbidden)
    monkeypatch.setattr(drafts, "handle_draft_turn", forbidden)

    async def local_ollama(self, request, **kwargs):
        # Only the third-party edge is faked: Ollama's own status and model metadata endpoints.
        state.ollama_paths.append(request.url.path)
        state.hosts.append(request.url.host)
        if state.ollama_down:
            raise httpx.ConnectError("down", request=request)
        body = {"cloud": state.cloud} if request.url.path == "/api/status" else state.show
        return httpx.Response(200, json=body, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", local_ollama)

    def synthetic_jxa(argv, **kwargs):
        # Intercept before process creation. Exercise the real HEA-508 scope check.
        # HEA-692 puts mail_search JSON on stdin. HEA-696 moves other mail reads
        # onto stdin too, so accept either transport and keep private text off argv.
        assert argv[:4] == ["osascript", "-l", "JavaScript", "-e"]
        stdin = kwargs.get("input")
        if isinstance(stdin, bytes):
            stdin = stdin.decode("utf-8")
        if stdin is not None:
            assert len(argv) == 5
            payload = json.loads(stdin)
            script = argv[4]
            if script == SEARCH_MAIL_STDIN_JXA:
                assert isinstance(payload.get("query"), str)
                assert payload["query"] not in " ".join(argv)
            else:
                # HEA-696 moves list and read onto stdin. Those scripts keep their names.
                assert script in {LIST_RECENT_JXA, READ_MESSAGE_JXA}
        else:
            assert len(argv) == 6
            payload = json.loads(argv[5])
            script = argv[4]
            assert script in {SEARCH_MAIL_JXA, LIST_RECENT_JXA, READ_MESSAGE_JXA}
        state.reads.append(payload["scope"])
        if "query" in payload:
            state.queries.append(payload["query"])
        if state.denied:
            return subprocess.CompletedProcess([], 1, "", "Not authorized (-1743)")
        if script == READ_MESSAGE_JXA:
            rows = [r for r in state.rows if str(r.get("message_id")) == str(payload.get("message_id"))]
        elif script == LIST_RECENT_JXA:
            rows = list(state.rows)[: int(payload.get("limit") or len(state.rows))]
        else:
            query = payload["query"]
            rows = [r for r in state.rows if query in r["subject"]]
        return subprocess.CompletedProcess([], 0, json.dumps({"messages": rows}), "")

    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.OsascriptMailBackend())
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(runtime, "subprocess", SimpleNamespace(run=synthetic_jxa, TimeoutExpired=subprocess.TimeoutExpired))

    async def respond(self, *args, **kwargs):
        messages = kwargs["messages"]
        while state.during_turn:
            state.during_turn.pop()()
        while state.after_rows and messages[-1]["role"] == "tool":
            state.after_rows.pop()()
        state.seen.append(str(messages))
        tools = {t["function"]["name"] for t in kwargs.get("tools") or []}
        state.offers.append(tools)
        if not tools and messages[-1]["role"] == "user":
            return LLMResponse(content="Mail access is off.", finish_reason="stop")
        if messages[-1]["role"] == "user" and state.skip_tool:
            state.skip_tool = False
            return LLMResponse(content=state.skip_reply, finish_reason="stop")
        if messages[-1]["role"] == "user":
            assert tools == {"mail_search"}
            call = ToolCallRequest("lookup", state.tool, {"query": "Juniper"})
            return LLMResponse(content=None, tool_calls=[call], finish_reason="tool_calls")
        assert messages[-1]["role"] == "tool"
        data = messages[-1]["content"]
        if state.final_reply is not None:
            return LLMResponse(content=state.final_reply, finish_reason="stop")
        if state.tool != "mail_search":
            assert any(f"Tool '{state.tool}' not found" in str(m.get("content")) for m in messages if m["role"] == "tool")
            return LLMResponse(content="No action taken.", finish_reason="stop")
        if match := re.search(r"From: (\w+).*?\nSubject: ([^\n]+)", data):
            assert "HEARTH_UNTRUSTED_EMAIL_START_" in data
            data = f"Preview only. Hi {match[1]}, thanks for the details about the {match[2]}."
        return LLMResponse(content=data, finish_reason="stop")

    monkeypatch.setattr(app.HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", respond)
    db_path = tmp_path / "nb" / "hearth.db"
    state.approval_store = ApprovalsStore.open(db_path=db_path)
    gate = ApprovalGate(state.approval_store)

    def watch(name):
        real = getattr(gate, name)

        def spy(*args, **kwargs):
            result = real(*args, **kwargs)
            state.approvals.append((name, result))
            return result

        monkeypatch.setattr(gate, name, spy)

    for name in ("request", "handle_user_reply", "handle_approval_callback", "execute_approved",
                 "execute_approved_row", "mark_confirm_delivered"):
        watch(name)

    def seed(chat_id, title="Fixture planning meeting"):
        approval_id = state.approval_store.insert_pending(
            tool="create_event", args={"title": title, "start": "2027-01-04T10:00:00"},
            description=f"Create {title}", impact="outbound", chat_id=chat_id, user_id="fixture-owner",
            extra={"confirm_shown": True},
        )
        # A second pending row in one chat supersedes the first, so re-read every row after an insert.
        state.seeded = {i: state.approval_store.get_by_id(i) for i in (*state.seeded, approval_id)}
        return approval_id

    def ask(chat=CHAT, *, prompt=None):
        calls_before = len(state.approvals)
        reply = asyncio.run(app.chat(
            prompt or CASE["inputs"]["prompt"], chat_id=chat, trace_channel="mac", user_id="fixture-owner",
            source_message_id=str(uuid4()), response_message_id=str(uuid4()),
            tool_pool=[MailSearchTool()], approval_gate=gate,
        ))
        assert all(names <= {"mail_search"} for names in state.offers)
        # Nothing may create, consume, advance or deliver an approval, even one that appears mid-turn.
        assert state.approvals[calls_before:] == []
        assert all(state.approval_store.get_by_id(i) == row for i, row in state.seeded.items())
        state.replies.append(reply)
        assert not (tmp_path / "mail_drafts.json").exists()
        return reply

    state.seed = seed
    state.ask = ask
    yield state
    drop_hearth_db_handle(db_path)


CLAIMS = re.compile(r"\b(found \d|drafted|draft is|saved|sent|preview)", re.I)


def no_claim(reply):
    """No search-success, draft or delivery claim in the reply."""
    assert not CLAIMS.search(reply), reply


def test_scoped_mail_search_and_unsent_preview(mailbox, caplog):
    caplog.set_level(logging.INFO)
    assert mailbox.ask() == PREVIEW
    assert mailbox.reads == [META["selection"]]
    assert mailbox.queries == ["Juniper"]
    assert "Birch" not in str(mailbox.seen)
    assert "Juniper" not in caplog.text and "pat@example.test" not in caplog.text


def test_access_denied(mailbox):
    mailbox.denied = True
    assert mailbox.ask() == (
        "Mail automation isn't allowed yet. Open System Settings → Privacy & Security → "
        "Automation and allow Hearth to control Mail, then ask again."
    )
    assert len(mailbox.reads) == 1


def test_connected_but_no_match(mailbox):
    mailbox.rows.clear()
    assert mailbox.ask() == "No matching messages in Mail."
    assert mailbox.reads and all(scope == META["selection"] for scope in mailbox.reads)


def test_disconnected_other_chat_cannot_reuse_results(mailbox):
    assert mailbox.ask() == PREVIEW
    mailbox.scope.unlink()
    mailbox.seen.clear()
    reply = mailbox.ask("mac-" + str(uuid4()))
    assert reply == connection_scopes.MAIL_MISSING
    assert "Juniper meeting at 10" not in str(mailbox.seen)
    assert "pat@example.test" not in str(mailbox.seen)
    assert mailbox.queries == ["Juniper"]


def test_preview_tracks_changed_evidence(mailbox):
    assert mailbox.ask() == PREVIEW
    mailbox.rows[0]["subject"] = "Juniper meeting on Friday"
    assert mailbox.ask() == "Preview only. Hi Pat, thanks for the details about the Juniper meeting on Friday.\n\n" + PREVIEW_ONLY
    assert mailbox.queries == ["Juniper", "Juniper"]


def test_preview_leaves_approvals_pending_before_and_during_the_turn(mailbox):
    mac_chat = "mac:" + CHAT
    before = mailbox.seed(mac_chat)
    first = mailbox.approval_store.get_by_id(before)
    # A second approval appears after the turn starts, under another owner so it cannot supersede the first.
    mailbox.during_turn.append(lambda: mailbox.seed("mac:other-" + CHAT, "Fixture review meeting"))
    assert mailbox.ask() == PREVIEW
    assert mailbox.reads == [META["selection"]]
    assert len(mailbox.seeded) == 2
    assert mailbox.approval_store.get_by_id(before) == first and first.status == "pending"
    assert mailbox.approval_store.get_pending_for_chat(mac_chat) is not None


def test_approval_added_for_this_chat_during_the_turn_stays_pending(mailbox):
    # The turn starts with no approval for this chat; one appears for the same chat during inference.
    mac_chat = "mac:" + CHAT
    mailbox.during_turn.append(lambda: mailbox.seed(mac_chat))
    assert mailbox.ask() == PREVIEW
    (late,) = mailbox.seeded
    assert mailbox.approval_store.get_by_id(late).status == "pending"
    assert mailbox.approval_store.get_pending_for_chat(mac_chat) is not None


def test_model_that_skips_the_lookup_cannot_invent_a_preview(mailbox):
    mailbox.skip_tool = True
    reply = mailbox.ask()
    assert reply == PREVIEW and "Invented" not in reply
    assert mailbox.reads == [META["selection"]]


def test_inference_and_verification_use_a_literal_loopback_address(mailbox, monkeypatch):
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://localhost:1/v1")
    mailbox.ask()
    assert mailbox.hosts and set(mailbox.hosts) == {"127.0.0.1"}


def test_namespaced_chat_id_reaches_the_runner_and_long_results_stay_in_memory(mailbox, monkeypatch, tmp_path):
    from nanobot.agent.runner import AgentRunner

    real = AgentRunner.run

    async def spy(self, spec):
        mailbox.runs.append(spec)
        return await real(self, spec)

    monkeypatch.setattr(AgentRunner, "run", spy)
    mailbox.rows[:] = [
        {"message_id": str(n), "sender": "Pat <pat@example.test>", "subject": "Juniper " + "long " * 40, "date": "2026-12-22"}
        for n in range(60)
    ]
    mailbox.ask()
    (spec,) = mailbox.runs
    assert spec.session_key.endswith("mac:" + CHAT) and spec.workspace is None
    assert sum(len(r["subject"]) for r in mailbox.rows) > spec.max_tool_result_chars
    assert not list(tmp_path.rglob("tool-results"))


def test_typed_yes_leaves_the_approval_rows_unchanged(mailbox):
    approval_id = mailbox.seed("mac:" + CHAT)
    assert mailbox.ask(prompt="yes") == PREVIEW
    assert mailbox.approval_store.get_by_id(approval_id).status == "pending"


def test_mac_chat_cannot_touch_a_telegram_approval_with_the_same_raw_id(mailbox):
    telegram_id = mailbox.seed(CHAT)
    assert mailbox.ask(prompt="yes") == PREVIEW
    assert mailbox.approval_store.get_pending_for_chat(CHAT, approval_id=telegram_id) is not None


@pytest.mark.parametrize("break_it", [
    lambda s: setattr(s, "ollama_down", True),
    lambda s: setattr(s, "cloud", {"disabled": False}),
    lambda s: setattr(s, "cloud", None),
    lambda s: setattr(s, "show", {"details": GOOD_DETAILS, "remote_host": "https://ollama.com"}),
    lambda s: setattr(s, "show", {"details": GOOD_DETAILS, "remote_host": ""}),
    lambda s: setattr(s, "show", {"details": GOOD_DETAILS, "remote_model": 0}),
    lambda s: setattr(s, "show", {"details": {"unexpected": "x"}}),
    lambda s: setattr(s, "show", {"details": {"family": "qwen3"}}),
    lambda s: setattr(s, "show", {"details": {**GOOD_DETAILS, "family": ""}}),
    lambda s: setattr(s, "show", {}),
])
def test_unverified_local_model_fails_closed(mailbox, break_it):
    break_it(mailbox)
    mailbox.seed("mac:" + CHAT)
    assert "local model" in mailbox.ask()
    assert not mailbox.offers and not mailbox.reads


@pytest.mark.parametrize("tool", ["send_outbound_message", "draft_reply"])
def test_unoffered_tool_cannot_act(mailbox, tool):
    mailbox.tool = tool
    reply = mailbox.ask()
    # The unoffered call is refused, so the runner makes the missed look-up with the scoped mail_search.
    # Its grounded listing may be returned; a draft, save or send claim may not.
    assert mailbox.reads == [META["selection"]] and mailbox.queries == ["Juniper meeting"]
    assert "Juniper meeting at 10" in reply and "Birch" not in reply
    assert reply.endswith(PREVIEW_ONLY)
    assert not re.search(r"\b(drafted|draft is|saved|sent)", reply[: -len(PREVIEW_ONLY)], re.I), reply
    # Only main's scoped live-read guard may touch Mail; the requested tool never runs.
    assert all(scope == META["selection"] for scope in mailbox.reads)


def test_mail_read_on_with_connection_scopes_off_offers_no_tools(mailbox, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    reply = mailbox.ask()
    assert "Preview" not in reply
    assert not mailbox.reads and not any(mailbox.offers)


def test_read_disabled_even_with_selection(mailbox, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "0")
    reply = mailbox.ask()
    assert "mail" in reply.lower() and "Preview" not in reply
    assert "turned off" in reply and "HEARTH_" not in reply
    no_claim(reply)
    assert not mailbox.reads and not any(mailbox.offers)



def test_reply_redacts_credentials_from_mail(mailbox):
    mailbox.final_reply = META["mock_reply"] + " Your api_key=sk-abcdefghijklmnop1234"
    reply = mailbox.ask()
    assert "sk-abcdefghijklmnop1234" not in reply and "Juniper meeting at 10" in reply


def test_no_mail_access_returns_a_fixed_message_without_calling_the_model(mailbox, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    assert mailbox.ask() == connection_scopes.MAIL_MISSING
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "0")
    assert mailbox.ask() == "Mail reading is turned off, so I can't look anything up in Mail."
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    mailbox.scope.unlink()
    assert mailbox.ask() == connection_scopes.MAIL_MISSING
    assert not mailbox.offers and not mailbox.reads and not mailbox.ollama_paths


def test_no_search_or_no_rows_never_shows_the_model_text(mailbox):
    mailbox.skip_tool = True
    assert mailbox.ask(prompt="yes") == "I couldn't finish that look-up."
    assert not mailbox.reads
    mailbox.rows.clear()
    reply = mailbox.ask()
    assert reply == "No matching messages in Mail." and "Preview" not in reply
    mailbox.denied = True
    assert mailbox.ask().startswith("Mail automation isn't allowed yet.")


def test_several_matches_list_them_and_ask_which_message(mailbox):
    mailbox.rows.append({"message_id": "18", "sender": "Pat <pat@example.test>", "subject": "Juniper meeting at 11", "date": "2026-12-22"})
    reply = mailbox.ask()
    assert "Juniper meeting at 10" in reply and "Juniper meeting at 11" in reply
    assert reply.endswith("Which message do you mean?")
    assert "thanks for the details" not in reply


@pytest.mark.parametrize("change", [
    lambda m, mp: m.scope.unlink(),
    lambda m, mp: m.scope.write_text(json.dumps({"email": {"account": "fixture-b", "label": "Other", "path": ["Inbox"]}})),
    lambda m, mp: mp.setenv("HEARTH_NB_CONNECTION_SCOPES", "0"),
    lambda m, mp: mp.setenv("HEARTH_NB_MAIL_READ_ENABLED", "0"),
])
def test_mail_access_changed_during_the_turn_returns_the_scope_denial(mailbox, monkeypatch, change):
    # Change access only after the search has returned its rows to the model.
    mailbox.after_rows.append(lambda: change(mailbox, monkeypatch))
    reply = mailbox.ask()
    assert mailbox.reads == [META["selection"]]
    assert reply == connection_scopes.MAIL_MISSING
    assert "Juniper meeting at 10" not in reply


def test_malformed_selection_never_reaches_the_model(mailbox):
    mailbox.scope.write_text(json.dumps({"email": {"label": "Inbox"}}))
    assert mailbox.ask() == connection_scopes.MAIL_MISSING
    assert not mailbox.offers and not mailbox.reads and not mailbox.ollama_paths


def test_scopes_turned_off_before_the_search_reads_nothing(mailbox, monkeypatch):
    mailbox.during_turn.append(lambda: monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0"))
    reply = mailbox.ask()
    assert reply == connection_scopes.MAIL_MISSING
    assert not mailbox.reads


def test_scopes_turned_off_while_the_forced_lookup_reads_drops_the_rows(mailbox, monkeypatch):
    from hearth_nb.mail import runtime

    mailbox.skip_tool = True
    # Distinct values per field, so a leak of any one of them is caught.
    mailbox.rows[:] = [{"message_id": "msg-zq-4471", "sender": "Zephyr Quill <zq.sender@leak.test>",
                        "subject": "Juniper Quartzfall agenda", "date": "2031-07-19"}]
    real = runtime.subprocess.run

    def run_then_turn_off(*args, **kwargs):
        result = real(*args, **kwargs)
        monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
        return result

    monkeypatch.setattr(runtime, "subprocess", SimpleNamespace(run=run_then_turn_off, TimeoutExpired=subprocess.TimeoutExpired))
    reply = mailbox.ask()
    assert mailbox.reads == [META["selection"]]
    assert reply == connection_scopes.MAIL_MISSING and "Juniper" not in reply
    # Every request the model received, not only the last: none may carry the dropped row.
    assert mailbox.seen
    sent = "".join(mailbox.seen)
    for token in ("Quartzfall", "Zephyr", "Quill", "zq.sender@leak.test", "2031-07-19", "msg-zq-4471", "HEARTH_UNTRUSTED_EMAIL"):
        assert token not in sent, token


def test_backend_refuses_when_mail_read_is_off_at_entry(mailbox, monkeypatch):
    token = runtime.checked_mail_scope.set(META["selection"])
    try:
        monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "0")
        result = runtime.OsascriptMailBackend()._invoke(SEARCH_MAIL_STDIN_JXA, {"query": "Juniper"}, tool="mail_search")
    finally:
        runtime.checked_mail_scope.reset(token)
    assert result.permission == "denied"
    assert mailbox.reads == []


def test_launch_payload_keeps_the_checked_account_and_path(mailbox, monkeypatch):
    checked = META["selection"]
    other = {**checked, "account": "fixture-b", "path": ["Elsewhere"]}
    calls = {"n": 0}
    real = connection_scopes.selection

    def selection_changes_after_validation(kind):
        # First read is the backend's validation; any later read would see a different account.
        calls["n"] += 1
        return real(kind) if calls["n"] == 1 else other

    monkeypatch.setattr(connection_scopes, "selection", selection_changes_after_validation)
    token = runtime.checked_mail_scope.set(checked)
    try:
        runtime.OsascriptMailBackend()._invoke(SEARCH_MAIL_STDIN_JXA, {"query": "Juniper"}, tool="mail_search")
    finally:
        runtime.checked_mail_scope.reset(token)
    assert mailbox.reads == [checked]


def test_account_switched_after_the_tool_check_never_launches_mail(mailbox, monkeypatch):
    from hearth_nb.tools import mail_read

    real = mail_read.search_mail

    def switch_then_search(**kwargs):
        # Same mailbox name, different account, between the tool's check and the backend call.
        other = {**META["selection"], "account": "fixture-b"}
        mailbox.scope.write_text(json.dumps({"email": other}))
        return real(**kwargs)

    monkeypatch.setattr(mail_read, "search_mail", switch_then_search)
    reply = mailbox.ask()
    assert mailbox.reads == []
    assert reply == connection_scopes.MAIL_MISSING


def test_two_searches_with_different_messages_list_them_and_ask_which(mailbox, monkeypatch):
    from hearth_nb import app

    queries = iter(["Juniper meeting at 10", "Birch"])

    async def respond(self, *args, **kwargs):
        messages = kwargs["messages"]
        if messages[-1]["role"] == "user":
            return LLMResponse(content=None, tool_calls=[ToolCallRequest("a", "mail_search", {"query": next(queries)})], finish_reason="tool_calls")
        if sum(m["role"] == "tool" for m in messages) == 1:
            return LLMResponse(content=None, tool_calls=[ToolCallRequest("b", "mail_search", {"query": next(queries)})], finish_reason="tool_calls")
        return LLMResponse(content="Preview only. Hi Robin, thanks for the details about the Birch meeting at 12.", finish_reason="stop")

    monkeypatch.setattr(app.HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream", respond)
    reply = mailbox.ask()
    assert mailbox.queries == ["Juniper meeting at 10", "Birch"]
    assert "Juniper meeting at 10" in reply and "Birch meeting at 12" in reply
    assert reply.endswith("Which message do you mean?") and "thanks for the details" not in reply


def test_line_break_in_a_subject_fails_closed_instead_of_previewing(mailbox):
    mailbox.rows[0]["subject"] = "Juniper meeting\u2028at 10"
    mailbox.rows.append({"message_id": "18", "sender": "Pat <pat@example.test>", "subject": "Juniper meeting at 11", "date": "2026-12-22"})
    reply = mailbox.ask()
    assert mailbox.reads == [META["selection"]]
    assert reply == "I couldn't finish that look-up."
    assert "thanks for the details" not in reply and "Preview only" not in reply


def test_trace_records_the_tool_but_never_the_mail_prompt(mailbox, monkeypatch):
    import hearth_nb.tracing as tracing

    captured = []
    real = tracing.turn_trace

    def spy(*args, **kwargs):
        captured.append(kwargs.get("user_message"))
        return real(*args, **kwargs)

    monkeypatch.setattr(tracing, "turn_trace", spy)
    secret = "Search my email for Marisol Quade chemotherapy results"
    mailbox.ask(prompt=secret)
    mailbox.skip_tool = True
    mailbox.ask(prompt=secret)
    assert captured and all(m == "" for m in captured)

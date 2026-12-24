from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb import app, approvals_store
from hearth_nb.action_journal import journal_store
from hearth_nb.approval_prompt import approval_summary_for_gated_tool
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.channels.telegram_batching import merge_inbound_messages
from hearth_nb.scheduled_tasks.guard import scheduled_run
from hearth_nb.shortcut_reply import mark_confirm_delivered_for_outbound_reply
from hearth_nb.tools import apple_notes as notes
from hearth_nb.tools import apple_notes_write as write

CREATE = 'Create an Apple note "Packing" in "Trips":  map <&>\ncompass. '
APPEND = 'Append to Apple note "Log" in "Trips": New entry'
AMBIGUOUS = 'Append to Apple note "Log": New entry'


@pytest.fixture
def settings(tmp_path, monkeypatch):
    # Exercise ordinary chat delivery even if an earlier eval enabled fixture mode.
    monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)
    monkeypatch.setenv(write.FLAG, "1")
    monkeypatch.setenv(notes.FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "0")
    monkeypatch.setattr(notes, "_invoke_live", lambda *_a, **_kw: pytest.fail("Live Apple Notes bridge invoked"))
    notes.set_apple_notes_fixture_for_tests((
        {"id": "trip-log", "title": "Log", "folder": "Trips", "body": "Original trip entry"},
        {"id": "work-log", "title": "Log", "folder": "Work", "body": "Original work entry"},
    ))
    yield app.HearthSettings(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434", ollama_model="llama3.2",
        ollama_num_ctx=4096, ollama_api_key="", ollama_keep_alive="30m",
        ollama_preload_on_startup=False, ollama_reasoning_effort=None,
    )
    notes.reset_apple_notes_fixture_for_tests()


def chat(settings, text, *, user_id="owner", trace_channel="hearth-nb"):
    return asyncio.run(app.chat(
        text, settings=settings, chat_id="notes-chat", user_id=user_id, trace_channel=trace_channel,
    ))


def test_create_exact_content_after_bound_approval(settings):
    gate = approval_gate_for(settings)
    reply = chat(settings, CREATE)
    pending = gate.get_pending("notes-chat")
    assert pending is not None
    assert pending.action_type == write.APPLE_NOTES_WRITE_ACTION
    assert all(text in reply for text in (
        'Folder = "Trips"', 'Title = "Packing"', r'Text = " map <&>\ncompass. "',
        f"yes:{pending.action_id}",
    ))
    assert not notes.scan_apple_notes("Packing")["rows"]
    assert "approval" in chat(settings, "yes")
    assert not notes.scan_apple_notes("Packing")["rows"]
    assert chat(settings, f"yes:{pending.action_id}") == "Created the Apple note."
    [created] = notes.scan_apple_notes("Packing")["rows"]
    assert created["folder"] == "Trips"
    assert notes.read_apple_note_text(created["id"]) == {"text": " map <&>\ncompass. "}
    assert chat(settings, f"yes:{pending.action_id}") == "Created the Apple note."
    assert len(notes.scan_apple_notes("Packing")["rows"]) == 1


def test_direct_notes_write_uses_supplied_gate_without_a_model(settings, monkeypatch):
    gate = approval_gate_for(settings)
    monkeypatch.setattr(app, "_provider", lambda *_: pytest.fail("Apple Notes invoked the model"))
    monkeypatch.setattr(
        "hearth_nb.channels.telegram_approvals.approval_gate_for",
        lambda *_: pytest.fail("Apple Notes replaced the supplied gate"),
    )

    async def direct_chat(text):
        return await app.chat(text, settings=settings, approval_gate=gate, chat_id="notes-chat", user_id="owner")

    reply = asyncio.run(direct_chat(APPEND))
    pending = gate.get_pending("notes-chat")
    assert f"yes:{pending.action_id}" in reply
    assert pending.payload["confirm_delivered_at"]
    assert asyncio.run(direct_chat(f"yes:{pending.action_id}")) == "Appended to the Apple note."


def test_typed_yes_requires_delivered_confirm_and_correct_sender(settings):
    gate = approval_gate_for(settings)
    reply = chat(settings, APPEND, trace_channel="telegram")
    pending = gate.get_pending("notes-chat")
    yes = f"yes:{pending.action_id}"
    assert chat(settings, yes, trace_channel="telegram") == reply
    mark_confirm_delivered_for_outbound_reply(gate, "notes-chat", reply, user_id="owner")
    assert "Appended" not in chat(settings, yes, user_id="someone-else")
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}
    assert chat(settings, yes) == "Appended to the Apple note."
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry\nNew entry"}
    assert notes.read_apple_note_text("work-log") == {"text": "Original work entry"}


def test_cancel_never_writes(settings):
    gate = approval_gate_for(settings)
    chat(settings, APPEND)
    pending = gate.get_pending("notes-chat")
    assert chat(settings, "cancel") == "Cancelled. Apple Notes was left unchanged."
    assert "Appended" not in chat(settings, f"yes:{pending.action_id}")
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}


def test_confirmation_cannot_approve_a_replacement_plan(settings, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "1")
    gate = approval_gate_for(settings)
    chat(settings, APPEND)
    previous = gate.get_pending("notes-chat")
    chat(settings, APPEND.replace("New entry", "Different entry"))
    current = gate.get_pending("notes-chat")
    assert current.action_id != previous.action_id
    assert "Different entry" in chat(settings, f"yes:{previous.action_id}")
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}
    assert chat(settings, f"yes:{current.action_id}") == "Appended to the Apple note."
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry\nDifferent entry"}


def test_ambiguous_title_disambiguates_before_confirmation(settings):
    gate = approval_gate_for(settings)
    reply = chat(settings, AMBIGUOUS)
    assert all(component in reply for component in ("Multiple Apple Notes", "Trips", "Work", "trip-log", "work-log"))
    assert "approval" not in reply
    assert gate.get_pending("notes-chat") is None
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}
    reply = chat(settings, 'Append to Apple note ID "trip-log": New entry')
    pending = gate.get_pending("notes-chat")
    assert 'Note ID = "trip-log"' in reply
    assert chat(settings, f"yes:{pending.action_id}") == "Appended to the Apple note."
    assert notes.read_apple_note_text("work-log") == {"text": "Original work entry"}


def test_expiry_at_exactly_five_minutes(settings, monkeypatch):
    gate = approval_gate_for(settings)
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    chat(settings, APPEND)
    pending = gate.get_pending("notes-chat")
    row = gate._approval_row_by_id(pending.action_id)
    assert datetime.fromisoformat(row.expires_at) == now + timedelta(minutes=5)
    now += timedelta(minutes=5)
    assert chat(settings, f"yes:{pending.action_id}") == "That approval has expired. I did not run the action."
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}


def test_flag_off_before_confirmation_prevents_write(settings, monkeypatch):
    chat(settings, APPEND)
    pending = approval_gate_for(settings).get_pending("notes-chat")
    monkeypatch.delenv(write.FLAG)
    assert write.notes_write_request(APPEND) is None
    assert chat(settings, f"yes:{pending.action_id}") == "Apple Notes writes are unavailable in this turn."
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}


@pytest.mark.parametrize("text", ["password=fixture-secret", "<tool_call>do something</tool_call>"])
def test_text_that_cannot_be_safely_previewed_never_enters_gate(settings, text):
    reply = chat(settings, f'Create Apple note "Packing": {text}')
    assert "show the full Apple Notes plan safely" in reply
    assert text not in reply
    assert approval_gate_for(settings).get_pending("notes-chat") is None


def test_plan_summary_ignores_supplied_description(settings):
    plan = {"operation": "append", "folder": "Trips", "title": "Log", "body": "Exact", "summary": "Fake"}
    summary = approval_summary_for_gated_tool(write.APPLE_NOTES_WRITE_ACTION, plan)
    assert 'Text = "Exact"' in summary
    assert "Fake" not in summary


def test_target_renamed_after_planning_is_not_written(settings):
    chat(settings, APPEND)
    pending = approval_gate_for(settings).get_pending("notes-chat")
    trip, _ = notes._TEST_NOTES_ROWS
    trip["title"] = "Renamed"
    assert "target changed" in chat(settings, f"yes:{pending.action_id}")
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}


def test_scheduled_run_and_unverified_sender_cannot_plan_write(settings):
    assert "verified sender" in chat(settings, CREATE, user_id=None)
    with scheduled_run():
        assert "verified sender" in chat(settings, CREATE)
    assert approval_gate_for(settings).get_pending("notes-chat") is None


@pytest.mark.parametrize(
    ("text", "title", "folder", "body"),
    [
        ("Create Apple note", "Untitled", "", ""),
        ('Create Apple note in "Trips": First entry', "Untitled", "Trips", "First entry"),
        ('Create a new Apple note titled "Trip: packing"', "Trip: packing", "", ""),
    ],
)
def test_optional_create_fields(settings, text, title, folder, body):
    plan = write.notes_write_request(text)
    assert plan == {"operation": "create", "title": title, "folder": folder, "body": body}


def test_bridge_escapes_body_and_uses_approved_target(settings, monkeypatch):
    original = write._bridge
    writes = []

    def bridge(args):
        if args.get("apply"):
            writes.append(args)
        return original(args)

    monkeypatch.setattr(write, "_bridge", bridge)
    chat(settings, CREATE)
    assert not writes
    pending = approval_gate_for(settings).get_pending("notes-chat")
    chat(settings, f"yes:{pending.action_id}")
    [args] = writes
    assert (args["folder_id"], args["title"], args["body"]) == ("Trips", "Packing", " map <&>\ncompass. ")
    assert "Packing<br> map &lt;&amp;&gt;<br>compass. " in args["html"]


@pytest.fixture
def jxa_notes(settings, monkeypatch):
    if not Path("/usr/bin/osascript").is_file():
        pytest.skip("Requires the macOS JavaScript for Automation runtime")
    state = {"folder_shared": False, "parent_shared": False, "body": "<div>First</div>",
             "modified": 1000, "creates": 0, "edit_before_set": False, "appends": 0}
    script = write._SCRIPT.removeprefix(notes._TRASH_LOOKUP).replace("function run(argv)", "function notesBridge(argv)")
    stub = """
    function run(argv) {
    ObjC.import("Foundation");
    function recentlyDeletedName() { return "Recently Deleted"; }
    const account = {id: () => "account", name: () => "iCloud"};
    const parent = {id: () => "parent", name: () => "Travel", container: () => account,
                    shared: () => state.parent_shared};
    const folder = {id: () => "folder", name: () => "Trips", container: () => parent,
                    shared: () => state.folder_shared, exists: () => true,
                    notes: {push() { state.creates++; }}};
    const note = {id: () => "trip-log", name: () => "Log", container: () => folder,
                  exists: () => true, shared: () => false, passwordProtected: () => false,
                  attachments: () => [], modificationDate: () => new Date(state.modified)};
    function beforeSet() {
        if (state.edit_before_set) state.body = "<div>Concurrent edit</div>";
    }
    Object.defineProperty(note, "body", {
        get: () => () => state.body,
        set(value) { beforeSet(); state.body = value; state.appends++; },
    });
    folder.notes.whose = function (criteria) {
        function matches() {
            return Object.entries(criteria).every(([key, value]) => {
                const current = note[key]();
                return current instanceof Date ? current.getTime() === value.getTime() : current === value;
            });
        }
        // A get resolves immediately, while a filtered setter resolves at the write.
        const selection = () => matches() ? [note] : [];
        selection[0] = {set body(value) {
            beforeSet();
            if (!matches()) throw Object.assign(new Error("No such object"), {errorNumber: -1728});
            state.body = state.normalize_on_set ? value.replace("<div>", "<p>").replace("</div>", "</p>") : value;
            state.appends++;
        }};
        return selection;
    };
    function Application() {
        const folders = () => [folder];
        folders.byId = () => folder;
        return {folders, accounts: {id: () => ["account"]}, defaultAccount: () => ({defaultFolder: () => folder}),
                notes: {byId: () => note, whose: () => () => [note]}, Note: data => data};
    }
    """

    def run_bridge(args):
        source = f"const state = {json.dumps(state)};\n{stub}\n{script}\n"
        source += "return JSON.stringify({result: JSON.parse(notesBridge(argv)), state});\n}"
        proc = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", source, json.dumps(args)],
            capture_output=True, text=True, timeout=10,
        )
        assert proc.returncode == 0, proc.stderr
        output = json.loads(proc.stdout)
        state.update(output["state"])
        return output["result"]

    monkeypatch.setattr(write, "_bridge", run_bridge)
    return state


@pytest.mark.parametrize("shared", ["folder_shared", "parent_shared"])
@pytest.mark.parametrize("when", ["before preview", "after preview"])
def test_shared_destination_refuses_create(settings, jxa_notes, shared, when):
    gate = approval_gate_for(settings)
    if when == "before preview":
        jxa_notes[shared] = True
        reply = chat(settings, CREATE)
        assert gate.get_pending("notes-chat") is None
    else:
        chat(settings, CREATE)
        pending = gate.get_pending("notes-chat")
        jxa_notes[shared] = True
        reply = chat(settings, f"yes:{pending.action_id}")
    assert "shared Apple Notes folder" in reply
    assert jxa_notes["creates"] == 0


@pytest.mark.parametrize("edit", ["none", "content", "timestamp", "at set"])
def test_append_rechecks_preview_snapshot_in_jxa(settings, jxa_notes, edit):
    chat(settings, APPEND)
    pending = approval_gate_for(settings).get_pending("notes-chat")
    if edit == "content":
        jxa_notes["body"] = "<div>Concurrent edit</div>"
    elif edit == "timestamp":
        jxa_notes["modified"] += 1
    elif edit == "at set":
        jxa_notes["edit_before_set"] = True
    reply = chat(settings, f"yes:{pending.action_id}")
    if edit == "none":
        assert reply == "Appended to the Apple note."
        assert jxa_notes["appends"] == 1
        assert jxa_notes["body"].startswith("<div>First</div>")
        assert "New entry" in jxa_notes["body"]
    else:
        assert "target changed" in reply
        assert jxa_notes["appends"] == 0
        assert jxa_notes["body"] == ("<div>First</div>" if edit == "timestamp" else "<div>Concurrent edit</div>")


def test_undo_append_verifies_jxa_readback(settings, jxa_notes, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(settings.data_dir / "nb" / "hearth.db"))
    chat(settings, APPEND)
    pending = approval_gate_for(settings).get_pending("notes-chat")
    assert chat(settings, f"yes:{pending.action_id}") == "Appended to the Apple note."
    store = journal_store(settings.data_dir)
    entry = store.newest_open("notes-chat")
    assert entry is not None
    jxa_notes["normalize_on_set"] = True
    assert chat(settings, "undo that") == "I couldn't verify the Apple Notes undo."
    assert jxa_notes["body"] == "<p>First</p>"
    assert store.newest_open("notes-chat") == entry


@pytest.fixture
def telegram_turn(settings, monkeypatch):
    channel = SimpleNamespace(send=AsyncMock())
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(telegram, "_goal_delivery_kwargs", lambda _: {})
    monkeypatch.setattr(telegram, "nb_telegram_progress_enabled", lambda: False)

    def deliver(message, **metadata):
        if isinstance(message, str):
            message = telegram.InboundMessage(
                channel="telegram", chat_id="notes-chat", sender_id="owner", content=message,
                metadata={"message_id": channel.send.await_count + 1, **metadata},
            )
        asyncio.run(telegram.deliver_turn(channel, settings, "", message))
        return channel.send.await_args.args[0].content

    return deliver


@pytest.mark.parametrize("persisted", ["0", "1"])
@pytest.mark.parametrize("expires_during_dispatch", [False, True])
def test_expired_approval_allows_fresh_telegram_turn(settings, monkeypatch, telegram_turn, persisted, expires_during_dispatch):
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", persisted)
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    gate = approval_gate_for(settings)
    chat(settings, APPEND)
    old = gate.get_pending("notes-chat")
    deadline = now + timedelta(minutes=5)
    if expires_during_dispatch:
        get_pending = gate.get_pending

        def read_at_deadline(chat_id):
            nonlocal now
            pending = get_pending(chat_id)
            now = deadline
            return pending

        monkeypatch.setattr(gate, "get_pending", read_at_deadline)
    else:
        now = deadline
    assert 'Title = "Packing"' in telegram_turn(CREATE)
    assert gate._approval_row_by_id(old.action_id).status == approvals_store.ApprovalStatus.EXPIRED
    assert gate.get_pending("notes-chat").action_id != old.action_id
    assert not notes.scan_apple_notes("Packing")["rows"]


@pytest.mark.parametrize("cancel", ["no", "no:<id>"])
@pytest.mark.parametrize("complete", [False, True])
def test_cancel_losing_claim_reports_write_state(settings, monkeypatch, cancel, complete):
    gate = approval_gate_for(settings)
    chat(settings, APPEND)
    pending = gate.get_pending("notes-chat")
    store = gate._approval_store_for(pending.action_type)
    deny = store.claim_for_deny

    def approval_wins(approval_id, **kwargs):
        kind, row = store.claim_for_execution(approval_id, chat_id="notes-chat", user_id="owner")
        assert kind == "ok"
        if complete:
            assert gate._run_executor(row) == "Appended to the Apple note."
        return deny(approval_id, **kwargs)

    monkeypatch.setattr(store, "claim_for_deny", approval_wins)
    assert chat(settings, cancel.replace("<id>", pending.action_id)) == (
        "Appended to the Apple note." if complete else "That action is already running."
    )


@pytest.mark.parametrize("cancel", ["no", "no:<id>"])
def test_telegram_cancel_after_pending_snapshot_reports_completed_write(settings, telegram_turn, monkeypatch, cancel):
    gate = approval_gate_for(settings)
    chat(settings, APPEND)
    pending = gate.get_pending("notes-chat")
    get_pending = gate.get_pending

    def approve_after_read(chat_id):
        monkeypatch.setattr(gate, "get_pending", get_pending)
        snapshot = get_pending(chat_id)
        assert gate.handle_user_reply(chat_id, f"yes:{pending.action_id}", user_id="owner") == "Appended to the Apple note."
        return snapshot

    monkeypatch.setattr(gate, "get_pending", approve_after_read)
    assert telegram_turn(cancel.replace("<id>", pending.action_id)) == "Appended to the Apple note."


@pytest.mark.parametrize("persisted", ["0", "1"])
def test_telegram_cancel_reports_completed_write_with_another_plan_pending(settings, monkeypatch, telegram_turn, persisted):
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", persisted)
    gate = approval_gate_for(settings)
    telegram_turn(APPEND)
    first = gate.get_pending("notes-chat")
    assert telegram_turn(f"yes:{first.action_id}") == "Appended to the Apple note."
    chat(settings, CREATE, trace_channel="telegram")
    second = gate.get_pending("notes-chat")
    assert second is not None and second.action_id != first.action_id
    cancel = f"no:{first.action_id}"
    assert telegram_turn(cancel, user_id="someone-else") != "Appended to the Apple note."
    assert telegram_turn(cancel, reply_to_message_id=1) == "Appended to the Apple note."
    still_pending = gate.get_pending("notes-chat")
    assert still_pending.action_id == second.action_id
    assert not still_pending.payload.get("confirm_delivered_at")
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry\nNew entry"}
    assert not notes.scan_apple_notes("Packing")["rows"]


@pytest.mark.parametrize("metadata", [
    {"voice_low_confidence": True}, {"inbound_voice": True}, {"inbound_audio": True},
])
def test_telegram_voice_cannot_approve_notes(settings, telegram_turn, metadata):
    gate = approval_gate_for(settings)
    telegram_turn(APPEND)
    pending = gate.get_pending("notes-chat")
    yes = f"yes:{pending.action_id}"
    assert "Type your reply or tap the approval button" in telegram_turn(yes, **metadata)
    assert gate.get_pending("notes-chat").action_id == pending.action_id
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}
    assert telegram_turn(yes) == "Appended to the Apple note."


@pytest.mark.parametrize("voice_marker", ["inbound_voice", "inbound_audio", "voice_low_confidence"])
def test_voice_in_later_batch_message_cannot_approve_notes(settings, telegram_turn, voice_marker):
    telegram_turn(APPEND)
    gate = approval_gate_for(settings)
    pending = gate.get_pending("notes-chat")
    merged = merge_inbound_messages([
        telegram.InboundMessage(channel="telegram", chat_id="notes-chat", sender_id="owner",
                                content="yes:", metadata={"message_id": 2}),
        telegram.InboundMessage(channel="telegram", chat_id="notes-chat", sender_id="owner",
                                content=pending.action_id, metadata={"message_id": 3, voice_marker: True}),
    ])
    assert "Type your reply or tap the approval button" in telegram_turn(merged)
    assert gate.get_pending("notes-chat").action_id == pending.action_id
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}


def test_telegram_buttons_can_approve_and_report_completed_notes_write(settings, telegram_turn):
    gate = approval_gate_for(settings)
    telegram_turn(APPEND)
    pending = gate.get_pending("notes-chat")
    callback = {"chat_id": "notes-chat", "user_id": "owner", "approval_id": pending.action_id, "message_id": 1}
    assert gate.handle_approval_callback(approved=True, **callback) == "Appended to the Apple note."
    assert gate.handle_approval_callback(approved=False, **callback) == "Appended to the Apple note."
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry\nNew entry"}


def test_preview_escapes_bidi_controls_in_all_fields(settings):
    controls = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    trip = notes._TEST_NOTES_ROWS[0]
    trip.update({"folder": f"Trips{controls}", "title": f"Log{controls}", "id": f"trip-log{controls}"})
    body = f"Café{controls}\n" + r"literal \u202e"
    reply = chat(settings, f'Append to Apple note ID "trip-log{controls}": {body}')
    escaped = r"\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    assert not any(control in reply for control in controls)
    assert all(field in reply for field in (
        f'Folder = "Trips{escaped}"', f'Title = "Log{escaped}"', f'Note ID = "trip-log{escaped}"',
        rf'Text = "Café{escaped}\nliteral \\u202e"',
    ))
    pending = approval_gate_for(settings).get_pending("notes-chat")
    for field in ("folder", "title", "note_id", "body"):
        plain = pending.payload[field].translate(dict.fromkeys(map(ord, controls)))
        assert write.notes_write_summary({**pending.payload, field: plain}) != pending.summary
    assert trip["body"] == "Original trip entry"
    assert chat(settings, f"yes:{pending.action_id}") == "Appended to the Apple note."
    assert trip["body"] == f"Original trip entry\n{body}"


def test_bidi_escapes_within_the_budget_preserve_the_note_body(settings, telegram_turn):
    body = "\u202e" * 550
    escaped = r"\u202e" * 550
    reply = telegram_turn(f'Append to Apple note ID "trip-log": {body}')
    assert f'Text = "{escaped}"' in reply
    pending = approval_gate_for(settings).get_pending("notes-chat")
    assert telegram_turn(f"yes:{pending.action_id}") == "Appended to the Apple note."
    assert notes.read_apple_note_text("trip-log") == {"text": f"Original trip entry\n{body}"}


@pytest.mark.parametrize("persisted", ["0", "1"])
def test_telegram_shorter_notes_request_after_oversized_voice_preview(settings, monkeypatch, telegram_turn, persisted):
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", persisted)
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    body = "\u202e" * 594
    assert telegram_turn(
        f'Append to Apple note ID "trip-log": {body}',
        inbound_voice=True, voice_low_confidence=True, voice_heard_for_note="synthetic transcript " * 10,
    ) == write.PREVIEW_UNAVAILABLE

    reply = telegram_turn(APPEND)
    pending = approval_gate_for(settings).get_pending("notes-chat")
    assert 'Text = "New entry"' in reply
    assert reply == pending.payload["confirm_prompt"]
    assert pending.payload["confirm_delivered_at"]
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}
    assert telegram_turn(f"yes:{pending.action_id}") == "Appended to the Apple note."
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry\nNew entry"}


def test_telegram_oversized_notes_refusal_preserves_concurrent_approval(settings, monkeypatch, telegram_turn):
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    gate = approval_gate_for(settings)
    store = gate._approval_store_for(write.APPLE_NOTES_WRITE_ACTION)
    fits = telegram.notes_approval_fits

    def check_after_replacement(text, buttons):
        store.insert_pending(
            tool="create_event", args={}, description="Synthetic calendar event", impact="outbound",
            chat_id="notes-chat", user_id="owner", approval_id="calendar-replacement",
        )
        return fits(text, buttons)

    monkeypatch.setattr(telegram, "notes_approval_fits", check_after_replacement)
    body = "\u202e" * 594
    assert telegram_turn(
        f'Append to Apple note ID "trip-log": {body}',
        inbound_voice=True, voice_low_confidence=True, voice_heard_for_note="synthetic transcript " * 10,
    ) == write.PREVIEW_UNAVAILABLE
    assert gate.get_pending("notes-chat").action_id == "calendar-replacement"


@pytest.mark.parametrize(("char", "count", "voice", "inline", "fits"), [
    ("\u202e", 594, False, True, True),
    ("\u202e", 600, False, True, True),
    ("\u202e", 594, True, True, False),  # 3,845 characters plus the transcript prefix.
    ("\u202e", 580, True, True, True),
    ("\u202e", 605, False, False, True),
    ("\u202e", 610, False, False, False),
    ("\u202e", 650, False, True, False),  # The escaped summary alone fits.
    ("\u202e", 700, False, True, False),
    ("‘", 650, False, True, False),
    ("’", 650, False, True, False),
])
def test_telegram_approval_budget_counts_escaped_text(settings, monkeypatch, char, count, voice, inline, fits):
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(telegram, "nb_telegram_progress_enabled", lambda: False)
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(token="123456789:fake-token", inline_keyboards=inline, rich_messages=False),
        telegram.MessageBus(), settings,
    )
    send_message = AsyncMock(return_value=SimpleNamespace(message_id=2))
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    channel._app_ready.set()
    gate = approval_gate_for(settings)
    store = gate._approval_store_for(write.APPLE_NOTES_WRITE_ACTION)
    approval_id = "n" * 32
    insert = store.insert_pending
    insert_pending = Mock(side_effect=lambda **kwargs: insert(approval_id=approval_id, **kwargs))
    monkeypatch.setattr(store, "insert_pending", insert_pending)

    body = char * count
    metadata = {"message_id": 1}
    prefix = ""
    if voice:
        from hearth_nb.voice.telegram_voice import low_confidence_prefix

        heard = "synthetic transcript " * 10
        metadata.update(voice_low_confidence=True, inbound_voice=True, voice_heard_for_note=heard)
        prefix = low_confidence_prefix(heard)
    message = telegram.InboundMessage(
        channel="telegram", chat_id="415", sender_id="owner",
        content=f'Append to Apple note ID "trip-log": {body}', metadata=metadata,
    )
    asyncio.run(telegram.deliver_turn(channel, settings, "", message))
    send_message.assert_awaited_once()
    sent = send_message.await_args
    reply = sent.kwargs["text"]
    pending = gate.get_pending("415")
    assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}
    if fits:
        assert pending is not None
        fallback = "" if inline else f"\n\n[yes:{pending.action_id}]\n[no:{pending.action_id}]"
        assert reply == prefix + pending.payload["confirm_prompt"] + fallback
        assert pending.payload["confirm_delivered_at"]
        assert (sent.kwargs.get("reply_markup") is not None) == inline
        assert len(reply) <= 4000
        escaped = r"\u202e" * count
        assert f'Text = "{escaped}"' in reply
    else:
        assert "I couldn't show the full Apple Notes plan safely" in reply
        assert sent.kwargs.get("reply_markup") is None
        assert r"\u202e" not in reply
        assert pending is None
        if voice or not inline:
            refused = store.get_by_id(approval_id)
            assert refused.status == approvals_store.ApprovalStatus.DENIED.value
            assert not refused.extra.get("confirm_delivered_at")
            fallback = "" if inline else f"\n\n[yes:{approval_id}]\n[no:{approval_id}]"
            assert len(prefix + refused.extra["confirm_prompt"] + fallback) > 4000
            assert gate.handle_user_reply("415", f"yes:{approval_id}", user_id="owner") != "Appended to the Apple note."
            assert gate.handle_approval_callback(
                chat_id="415", user_id="owner", approved=True, approval_id=approval_id, message_id=2,
            ) != "Appended to the Apple note."
            assert notes.read_apple_note_text("trip-log") == {"text": "Original trip entry"}
        else:
            insert_pending.assert_not_called()

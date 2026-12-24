"""HEA-449 synthetic notebook and Apple Notes undo coverage."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.action_journal import journal_store, record_list_add
from hearth_nb.app import HearthSettings, chat
from hearth_nb.channels import telegram_approvals
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.lists.runtime import get_lists_store
from hearth_nb.notebook.runtime import notebook_backend_from_env
from hearth_nb.notebook.store import save_note, update_note_body
from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context
from hearth_nb.send_turn import media_caption_turn
from hearth_nb.tools import apple_notes, apple_notes_write
from hearth_nb.undo_turn import try_undo_turn_reply

CHAT_ID = "449"


@pytest.fixture
def synthetic(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    for key in ("UNDO", "NOTES", "APPLE_NOTES_WRITE", "APPLE_NOTES", "LISTS"):
        monkeypatch.setenv(f"HEARTH_NB_{key}_ENABLED", "1")
    monkeypatch.setattr("hearth_nb.app._provider", lambda *_: SimpleNamespace(aclose=AsyncMock()))
    monkeypatch.setattr(apple_notes, "_invoke_live", lambda *_a, **_kw: pytest.fail("Live Notes bridge"))
    apple_notes.set_apple_notes_fixture_for_tests((
        {"id": "log", "title": "Log", "folder": "Trips", "body": "Original\n entry"},
        {"id": "other", "title": "Log", "folder": "Work", "body": "Other note"},
    ))
    settings = HearthSettings(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434", ollama_model="llama3.2",
        ollama_num_ctx=4096, ollama_api_key="", ollama_keep_alive="30m", ollama_preload_on_startup=False, ollama_reasoning_effort=None,
        intent_router_mode="deterministic",
    )
    yield settings
    apple_notes.reset_apple_notes_fixture_for_tests()


def say(settings, text, *, message_id=None):
    return asyncio.run(chat(
        text, settings=settings, chat_id=CHAT_ID, user_id="synthetic-user",
        source_message_id=str(message_id) if message_id else None,
    ))


def undo(message_id):
    return try_undo_turn_reply("undo that", chat_id=CHAT_ID, source_message_id=str(message_id))


def note_row(settings):
    backend = notebook_backend_from_env(settings.data_dir)
    row = backend._conn.execute("SELECT * FROM notes").fetchone()
    return dict(row) if row else None


def confirm_notes(settings, text):
    assert "yes:" in say(settings, text)
    pending = approval_gate_for(settings).get_pending(CHAT_ID)
    return say(settings, f"yes:{pending.action_id}")


def test_note_save_edit_delete_restore_exact_row(synthetic, monkeypatch):
    settings = synthetic
    monkeypatch.setenv("HEARTH_NB_DRAFT_FROM_SOURCE_ENABLED", "1")
    assert say(settings, "Take a note: Synthetic heading and Original    entry", message_id=1) == "Saved that note."
    saved = note_row(settings)
    assert saved["status"] == "active"
    assert say(settings, "Edit that note to Changed entry", message_id=2) == "Updated that note."
    edited = note_row(settings)
    assert edited["body"] == "Changed entry"
    assert say(settings, "Forget that note", message_id=3) == "Forgot that note."
    assert note_row(settings)["status"] == "deleted"

    assert undo(4) == "Undid: restored deleted note #1."
    assert note_row(settings) == edited
    assert undo(5) == "Undid: restored the prior version of note #1."
    assert note_row(settings) == saved
    assert undo(6) == "Undid: removed saved note #1."
    assert note_row(settings) is None
    assert undo(7) == "Nothing to undo."


def test_notes_share_undo_order_with_existing_actions(synthetic):
    settings = synthetic
    assert say(settings, "Note that synthetic itinerary", message_id=10) == "Saved that note."
    lists = get_lists_store()
    lists.add_items(chat_id=CHAT_ID, list_name="shopping", items=["compass"])
    record_list_add(chat_id=CHAT_ID, list_name="shopping", items=["compass"])
    assert confirm_notes(settings, 'Append to Apple note "Log" in "Trips": Synthetic addition') == "Appended to the Apple note."

    reply = say(settings, "undo that", message_id=11)
    assert reply == "Undid: Apple Notes append for 'Log'."
    assert apple_notes.read_apple_note_text("log") == {"text": "Original\n entry"}
    assert apple_notes.read_apple_note_text("other") == {"text": "Other note"}
    assert say(settings, "undo that", message_id=11) == reply
    assert "removed 1 item(s) from shopping" in undo(12)
    assert undo(13) == "Undid: removed saved note #1."
    assert undo(14) == "Nothing to undo."


@pytest.mark.parametrize("has_list_action", [False, True], ids=["empty", "list-add"])
def test_undo_keeps_selection_when_notebook_save_commits(synthetic, monkeypatch, has_list_action):
    settings = synthetic
    store = journal_store()
    backend = notebook_backend_from_env(settings.data_dir)
    lists = get_lists_store()
    expected = "Nothing to undo."
    if has_list_action:
        lists.add_items(chat_id=CHAT_ID, list_name="shopping", items=["compass"])
        record_list_add(chat_id=CHAT_ID, list_name="shopping", items=["compass"])
        expected = "Undid: removed 1 item(s) from shopping."

    newest_open = store.newest_open

    def save_after_selection(*args, **kwargs):
        row = newest_open(*args, **kwargs)
        monkeypatch.setattr(store, "newest_open", newest_open)
        _, result = save_note(backend, body="Concurrent entry", source_message_id=15, source_chat_id=CHAT_ID)
        assert result == "created"
        return row

    monkeypatch.setattr(store, "newest_open", save_after_selection)
    assert say(settings, "undo that", message_id=16) == expected
    assert lists.items_for_list(chat_id=CHAT_ID, list_name="shopping")[0] == []
    assert say(settings, "undo that", message_id=16) == expected
    assert note_row(settings)["body"] == "Concurrent entry"
    assert say(settings, "undo that", message_id=17) == "Undid: removed saved note #1."
    assert note_row(settings) is None


def test_apple_notes_without_safe_inverse_can_be_skipped(synthetic):
    settings = synthetic
    assert confirm_notes(settings, 'Append to Apple note "Log" in "Trips": Synthetic addition') == "Appended to the Apple note."
    assert confirm_notes(settings, 'Create Apple note "New Log" in "Trips": Synthetic entry') == "Created the Apple note."
    assert undo(20) == "I can't undo the Apple Notes create for 'New Log' safely."
    trip, *_ = apple_notes._TEST_NOTES_ROWS
    trip["body"] += "\nConcurrent change"
    assert undo(21) == "I can't undo the Apple Notes append for 'Log' safely."
    assert apple_notes.read_apple_note_text("log")["text"].endswith("Concurrent change")
    assert undo(22) == "Nothing to undo."


def test_flag_off_does_not_record_new_actions(synthetic, monkeypatch):
    settings = synthetic
    monkeypatch.delenv("HEARTH_NB_UNDO_ENABLED")
    assert say(settings, "Note that synthetic itinerary") == "Saved that note."
    assert confirm_notes(settings, 'Append to Apple note "Log" in "Trips": Synthetic addition') == "Appended to the Apple note."
    assert undo(25) is None
    assert journal_store().newest_open(CHAT_ID) is None


def test_telegram_ids_are_scoped_to_chat(synthetic):
    settings = synthetic
    backend = notebook_backend_from_env(settings.data_dir)
    save_note(backend, body="Synthetic first note", source_message_id=1, source_chat_id=CHAT_ID)
    save_note(backend, body="Synthetic second note", source_message_id=1, source_chat_id="other-chat")
    assert undo(26) == "Undid: removed saved note #1."
    assert try_undo_turn_reply("undo that", chat_id="other-chat", source_message_id="26") == (
        "Undid: removed saved note #2."
    )


def test_apple_notes_repeated_appends_restore_each_previous_body(synthetic):
    settings = synthetic
    for entry in ("First synthetic entry", "Second synthetic entry"):
        assert confirm_notes(settings, f'Append to Apple note "Log" in "Trips": {entry}') == "Appended to the Apple note."
    assert undo(29) == "Undid: Apple Notes append for 'Log'."
    assert apple_notes.read_apple_note_text("log") == {"text": "Original\n entry\nFirst synthetic entry"}
    assert undo(30) == "Undid: Apple Notes append for 'Log'."
    assert apple_notes.read_apple_note_text("log") == {"text": "Original\n entry"}


def test_concurrent_apple_notes_approvals_are_undone_in_write_order(synthetic, monkeypatch):
    settings = synthetic
    request = 'Append to Apple note "Log" in "Trips": '
    first_written = Event()
    release_first = Event()
    second_executing = Event()
    record = apple_notes_write.record_apple_notes_write
    summary = apple_notes_write.notes_write_summary

    def pause_first_record(*args, **kwargs):
        if not first_written.is_set():
            first_written.set()
            assert release_first.wait(10)
        return record(*args, **kwargs)

    def observe_second_approval(plan):
        if plan.get("action_id") and plan["body"] == "Second entry":
            second_executing.set()
        return summary(plan)

    monkeypatch.setattr(apple_notes_write, "record_apple_notes_write", pause_first_record)
    monkeypatch.setattr(apple_notes_write, "notes_write_summary", observe_second_approval)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(confirm_notes, settings, request + "First entry")
        try:
            assert first_written.wait(10)
            second = executor.submit(confirm_notes, settings, request + "Second entry")
            assert second_executing.wait(10)
            # Let a second write overtake the first journal insert if the lock permits it.
            wait([second], timeout=0.5)
        finally:
            release_first.set()
        assert first.result() == second.result() == "Appended to the Apple note."

    assert undo(40) == "Undid: Apple Notes append for 'Log'."
    assert apple_notes.read_apple_note_text("log") == {"text": "Original\n entry\nFirst entry"}
    assert undo(41) == "Undid: Apple Notes append for 'Log'."
    assert apple_notes.read_apple_note_text("log") == {"text": "Original\n entry"}


@pytest.mark.parametrize("reload_gate", [False, True])
def test_apple_notes_undo_uses_turn_data_dir(synthetic, monkeypatch, reload_gate):
    settings = synthetic
    monkeypatch.delenv("HEARTH_HEARTH_DB")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir / "process"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    assert say(settings, "Take a note: Older synthetic note") == "Saved that note."
    assert "yes:" in say(settings, 'Append to Apple note "Log" in "Trips": Synthetic addition')
    pending = approval_gate_for(settings).get_pending(CHAT_ID)
    if reload_gate:
        monkeypatch.delitem(telegram_approvals._GATES, str(settings.data_dir.resolve()))
    assert say(settings, f"yes:{pending.action_id}") == "Appended to the Apple note."

    assert say(settings, "undo that", message_id=42) == "Undid: Apple Notes append for 'Log'."
    assert apple_notes.read_apple_note_text("log") == {"text": "Original\n entry"}
    assert note_row(settings)["body"] == "Older synthetic note"
    assert say(settings, "undo that", message_id=43) == "Undid: removed saved note #1."
    assert journal_store().newest_open(CHAT_ID) is None


def test_telegram_replay_after_apple_notes_inverse_commit(synthetic, monkeypatch):
    settings = synthetic
    assert say(settings, "Take a note: Synthetic original") == "Saved that note."
    assert confirm_notes(settings, 'Append to Apple note "Log" in "Trips": Synthetic addition') == "Appended to the Apple note."
    store = journal_store()
    older_id, newer_id = [row[0] for row in store._conn.execute("SELECT id FROM action_journal ORDER BY rowid")]

    mark_undone = store.mark_undone

    def crash_before_reply(action_id):
        assert mark_undone(action_id)
        raise SystemExit("crash before reply save")

    with monkeypatch.context() as crash:
        crash.setattr(store, "mark_undone", crash_before_reply)
        with pytest.raises(SystemExit, match="crash before reply save"):
            undo(32)
    assert store.newest_open(CHAT_ID).id == older_id
    assert store._conn.execute("SELECT undone_at FROM action_journal WHERE id=?", (newer_id,)).fetchone()[0]
    assert undo(32) == "I couldn't verify that I undid the last action."
    assert store.newest_open(CHAT_ID).id == older_id
    assert apple_notes.read_apple_note_text("log") == {"text": "Original\n entry"}
    assert undo(33) == "Undid: removed saved note #1."


def test_undo_shortcut_ignores_forwarded_text(synthetic):
    settings = synthetic
    assert say(settings, "Take a note: Synthetic original") == "Saved that note."
    with media_caption_turn():
        assert undo(34) is None
    assert note_row(settings)["body"] == "Synthetic original"
    assert undo(34) == "Undid: removed saved note #1."


def test_note_undo_detects_same_second_revision(synthetic, monkeypatch):
    settings = synthetic
    monkeypatch.setattr("hearth_nb.notebook.store._utc_now", lambda: "2026-12-24T10:00:00+00:00")
    backend = notebook_backend_from_env(settings.data_dir)
    note, result = save_note(backend, body="Original", source_message_id=1, source_chat_id=CHAT_ID)
    assert result == "created"
    before = note_row(settings)
    set_reminder_turn_context(ReminderTurnContext(chat_id="other-chat", user_turn_text="edit", source_message_id="1"))
    try:
        for body in ("Changed", "Original"):
            assert update_note_body(backend, note.id, body)[1] == "updated"
    finally:
        set_reminder_turn_context(None)
    after = note_row(settings)
    assert before == {**after, "revision": before["revision"]}
    assert after["revision"] == before["revision"] + 2
    assert undo(35) == "Note #1 changed after that action. I left it alone."
    assert note_row(settings) == after


def test_existing_notebook_rows_can_be_edited_and_restored(synthetic):
    settings = synthetic
    assert say(settings, "Take a note: Old record") == "Saved that note."
    backend = notebook_backend_from_env(settings.data_dir)
    with backend._conn:
        backend._conn.execute("ALTER TABLE notes DROP COLUMN revision")
    existing = note_row(settings)
    assert existing["body"] == "Old record"
    assert existing["revision"] == 0
    assert say(settings, "Edit that note to Revised record") == "Updated that note."
    assert note_row(settings)["revision"] == 1
    assert undo(37) == "Undid: restored the prior version of note #1."
    assert note_row(settings) == existing


def test_unverified_notes_undo_keeps_journal_entry(synthetic, monkeypatch):
    settings = synthetic
    assert confirm_notes(settings, 'Append to Apple note "Log" in "Trips": Synthetic addition') == "Appended to the Apple note."
    entry = journal_store().newest_open(CHAT_ID)
    monkeypatch.setattr(apple_notes_write, "_bridge", lambda args: {"written": False})
    assert undo(36) == "I couldn't verify the Apple Notes undo."
    assert journal_store().newest_open(CHAT_ID) == entry
    assert undo(36) == "I couldn't verify the Apple Notes undo."


def test_interleaved_notes_edit_and_unscoped_registration_preserve_undo(synthetic, monkeypatch):
    import re
    from hearth_nb.channels import telegram_approvals
    settings = synthetic
    monkeypatch.setenv("HEARTH_NB_APPLE_NOTES_EDIT_ENABLED", "1")
    assert say(settings, "Take a note: Keep notebook entry") == "Saved that note."
    prompt = say(settings, 'Append to Apple note "Log" in "Trips": Synthetic addition')
    approval_id = re.search(r"yes:([A-Za-z0-9_-]+)", prompt).group(1)
    # Interleave an Apple Notes rename request from another chat and an unscoped registration (data_dir=None).
    rename_prompt = asyncio.run(chat('Rename Apple note "Log" in "Work" to "Log Renamed"', settings=settings, chat_id="other-chat", user_id="synthetic-user"))
    assert "yes:" in rename_prompt
    apple_notes_write.register_notes_write_executor(telegram_approvals.approval_gate_for(settings))
    assert say(settings, f"yes:{approval_id}") == "Appended to the Apple note."
    assert undo(38) == "Undid: Apple Notes append for 'Log'."
    assert note_row(settings)["body"] == "Keep notebook entry"

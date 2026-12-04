"""HEA-75/76/78: local notes, people, and chat-scoped recall."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.notebook_store import (
    clear_notebook_for_eval,
    count_messages,
    get_person_by_name,
    list_active_notes,
    save_note,
    search_conversations,
    set_note_write_failure_for_eval,
)
from hearth_daemon.notebook_turn import try_handle_notebook_turn
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tool_prepare import (
    MAX_OFFERED_TOOLS_PER_TURN,
    offered_tools_for_user_turn,
)
from hearth_daemon.tools.catalog import HEARTH_TOOL_CATALOG


def _store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "hearth.db")


def _turn(store: MemoryStore, text: str, chat_id: str = "chat-1"):
    message = store.append_message(chat_id, "user", text)
    return try_handle_notebook_turn(
        store,
        chat_id=chat_id,
        user_text=text,
        source_message_id=message.id,
    )


def test_favorite_tea_note_is_left_for_preferences(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert _turn(store, "note that my favorite tea is oolong") is None
    assert list_active_notes(store) == []
    note = _turn(store, "Note that the wifi code is in the drawer")
    assert note is not None and note.status == "created"
    person = _turn(store, "my sister is Maya")
    assert person is not None and person.status in {"created", "updated"}
    assert get_person_by_name(store, "Maya") is not None
    store.close()


def test_note_create_is_idempotent_and_delete_is_safe(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = _turn(store, "Note that the wifi code is in the drawer")
    second = _turn(store, "Note that the wifi code is in the drawer")
    assert first is not None and first.status == "created"
    assert second is not None and second.status == "already"
    assert len(list_active_notes(store)) == 1
    gone = _turn(store, "Forget the note about wifi")
    again = _turn(store, "Forget the note about wifi")
    assert gone is not None and gone.status == "deleted"
    assert again is not None and again.status == "missing"
    assert list_active_notes(store) == []
    store.close()


def test_soft_delete_then_clear_keeps_the_database_valid(tmp_path: Path) -> None:
    store = _store(tmp_path)
    saved = _turn(store, "Note that the wifi code is in the drawer")
    assert saved is not None and saved.status == "created"
    deleted = _turn(store, "Forget the note about wifi")
    assert deleted is not None and deleted.status == "deleted"
    clear_notebook_for_eval(store)
    again = _turn(store, "Note that the spare key is in the bowl")
    assert again is not None and again.status == "created"
    integrity = store._conn.execute("PRAGMA integrity_check").fetchone()  # noqa: SLF001
    assert integrity is not None and integrity[0] == "ok"
    store.close()


def test_note_write_failure_does_not_confirm(tmp_path: Path) -> None:
    store = _store(tmp_path)
    set_note_write_failure_for_eval(True)
    try:
        result = _turn(store, "Note that the wifi code is in the drawer")
    finally:
        set_note_write_failure_for_eval(False)
    assert result is not None
    assert result.status == "failed"
    assert "saved that note" not in result.reply.lower()
    assert list_active_notes(store) == []
    store.close()


def test_password_note_and_person_are_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    note = _turn(store, "Note that my password is hunter2")
    person = _turn(store, "Sam's password is hunter2")
    assert note is not None and "password" in note.reply.lower()
    assert person is not None and person.status == "refused"
    assert list_active_notes(store) == []
    assert get_person_by_name(store, "Sam") is None
    store.close()


def test_people_upsert_and_phone_waits_for_yes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _turn(store, "Sam is my manager")
    again = _turn(store, "Sam is my manager")
    assert again is not None and again.status == "updated"
    assert get_person_by_name(store, "Sam") is not None
    asked = _turn(store, "Maya's phone is 555-0100")
    assert asked is not None and asked.status == "missing"
    _turn(store, "My sister is Maya")
    asked = _turn(store, "Maya's phone is 555-0100")
    assert asked is not None and "yes" in asked.reply.lower()
    assert get_person_by_name(store, "Maya").phone is None  # type: ignore[union-attr]
    saved = _turn(store, "yes")
    assert saved is not None and saved.status == "saved"
    assert "555-0100" not in saved.reply
    assert get_person_by_name(store, "Maya").phone == "555-0100"  # type: ignore[union-attr]
    store.close()


def test_conversation_search_is_scoped_and_has_no_side_effects(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.append_message("chat-a", "user", "We decided to send the landlord letter on Friday.")
    store.append_message("chat-b", "user", "We decided to paint the hall blue.")
    before = count_messages(store)
    question = store.append_message("chat-a", "user", "What did we decide about the landlord letter?")
    result = try_handle_notebook_turn(
        store,
        chat_id="chat-a",
        user_text=question.content,
        source_message_id=question.id,
    )
    assert result is not None and result.status == "found"
    assert "landlord letter" in result.reply
    assert "paint the hall" not in result.reply
    assert count_messages(store) == before + 1
    other = store.append_message("chat-b", "user", "What did we decide about the landlord letter?")
    missed = try_handle_notebook_turn(
        store,
        chat_id="chat-b",
        user_text=other.content,
        source_message_id=other.id,
    )
    assert missed is not None and missed.status == "missing"
    assert "Friday" not in missed.reply
    store.close()


def test_summary_used_only_when_verbatim_misses(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.upsert_thread_summary(
        "chat-1",
        "Talked about the landlord letter timeline.",
        covered_through_message_id=0,
        summarized_count=0,
        source_fingerprint="eval-fixture",
        token_estimate=12,
        summarizer_temperature=0.0,
    )
    hits, code = search_conversations(store, chat_id="chat-1", query="landlord letter")
    assert code == "ok" and hits and hits[0].kind == "summary"
    store.append_message("chat-1", "user", "We decided to send the landlord letter on Friday.")
    hits, _code = search_conversations(store, chat_id="chat-1", query="landlord letter")
    assert hits and hits[0].kind == "message"
    assert "Friday" in hits[0].content
    store.close()


def test_note_body_is_not_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = _store(tmp_path)
    secret = "wifi code is in the drawer"
    with caplog.at_level(logging.INFO):
        save_note(store, body=secret, source_message_id=1, source_chat_id="c")
    assert secret not in caplog.text
    assert any("note_action" in rec.message for rec in caplog.records)
    store.close()


@pytest.mark.asyncio
async def test_note_turn_does_not_call_model_preference_still_does(tmp_path: Path) -> None:
    memory = _store(tmp_path)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        agent=MagicMock(),
        settings=Settings(),
    )
    import hearth_daemon.session as session_mod

    calls = {"n": 0}

    async def _chat(*_a, **_k) -> str:
        calls["n"] += 1
        return "model-reply"

    original = session_mod.chat
    session_mod.chat = _chat  # type: ignore[assignment]
    try:
        note = await service.handle_turn("1", "Note that the wifi code is in the drawer")
        assert calls["n"] == 0
        assert "Saved that note" in note.reply
        pref = await service.handle_turn("1", "Remember that my favorite color is green")
        assert calls["n"] == 1
        assert memory.get_preference("favorite_color") is not None
        assert pref.preference_saved == ("favorite_color", "green")
        assert get_person_by_name(memory, "Maya") is None
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


def test_advertised_tools_never_exceed_seven() -> None:
    names = [entry.name for entry in HEARTH_TOOL_CATALOG]
    assert len(offered_tools_for_user_turn("Hello", names)) <= MAX_OFFERED_TOOLS_PER_TURN
    assert len(offered_tools_for_user_turn("Search the web for cats", names)) <= (
        MAX_OFFERED_TOOLS_PER_TURN
    )

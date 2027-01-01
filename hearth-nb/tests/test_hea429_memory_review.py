"""HEA-429: numbered memory view, correct and forget one item (deterministic notebook turn)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.document_memory import hearth_db_store
from hearth_nb.memory_review import reset_pending_for_tests
from hearth_nb.notebook.chat_hook import try_notebook_early_reply
from hearth_nb.notebook.runtime import notebook_backend_from_env
from hearth_nb.notebook.store import list_active_notes, save_note, upsert_person


@pytest.fixture()
def mem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    reset_pending_for_tests()
    store = hearth_db_store(tmp_path)
    store.set_preference("coffee", "oat flat white")
    store.set_preference("seat", "aisle")
    backend = notebook_backend_from_env(tmp_path)
    upsert_person(backend, name="Maya", relationship="sister")
    upsert_person(backend, name="Mark", relationship="neighbor")
    save_note(backend, body="Parking code is on the fridge", source_message_id=None, source_chat_id=None)
    yield tmp_path, store, backend
    reset_pending_for_tests()


def _say(data: Path, text: str, chat: str = "c1") -> str | None:
    return try_notebook_early_reply(text, data_dir=data, chat_id=chat, source_message_id=None)


def test_review_lists_everything_numbered(mem) -> None:
    out = _say(mem[0], "What do you remember about me?")
    assert "1. coffee: oat flat white" in out
    assert "2. seat: aisle" in out
    assert "3. Mark: your neighbor" in out
    assert "4. Maya: your sister" in out
    assert "5. note: Parking code is on the fridge" in out
    assert "Content from" not in out


def test_empty_memory_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    assert "don't have anything saved" in _say(tmp_path, "What do you remember about me?")


def test_correct_by_name_confirms_then_changes_only_that_item(mem) -> None:
    data, store, _ = mem
    ask = _say(data, "Change my coffee to decaf")
    assert "Change this: coffee: oat flat white" in ask and "To: decaf" in ask and "yes or no" in ask
    assert store.get_preference("coffee").value == "oat flat white"  # nothing before yes
    done = _say(data, "yes")
    assert "Was: coffee: oat flat white" in done and "Now: coffee: decaf" in done
    assert store.get_preference("coffee").value == "decaf"
    assert store.get_preference("seat").value == "aisle"
    assert "1. coffee: decaf" in _say(data, "What do you remember about me?")


def test_forget_by_number_removes_only_that_item(mem) -> None:
    data, store, backend = mem
    ask = _say(data, "Forget number 2")
    assert ask == "Forget this: seat: aisle? Reply yes or no."
    assert store.get_preference("seat") is not None
    assert "Forgot: seat: aisle" in _say(data, "yes")
    assert store.get_preference("seat") is None
    assert store.get_preference("coffee") is not None
    assert len(list_active_notes(backend)) == 1


def test_no_leaves_everything(mem) -> None:
    data, store, _ = mem
    _say(data, "forget number 1")
    assert "nothing was changed" in _say(data, "no")
    assert store.get_preference("coffee") is not None
    assert "yes" not in (_say(data, "yes") or "")  # pending is gone; plain yes is not a memory action


def test_forget_person_and_note_by_name(mem) -> None:
    data, _, backend = mem
    _say(data, "Forget number 4")
    assert "Forgot: Maya" in _say(data, "yes")
    _say(data, "Forget number 4")
    assert "Forgot: note:" in _say(data, "yes")
    assert list_active_notes(backend) == []
    assert "Maya" not in _say(data, "What do you remember about me?")


def test_ambiguous_name_asks_and_changes_nothing(mem) -> None:
    data, _, _ = mem
    upsert_person(mem[2], name="Dana", relationship="sister")
    out = _say(data, "forget sister")
    assert "Which one" in out and "Maya: your sister" in out and "Dana: your sister" in out
    assert "Nothing was changed" in out
    assert "yes" not in (_say(data, "yes") or "")


def test_missing_item_is_honest(mem) -> None:
    data, _, _ = mem
    assert "no number 9" in _say(data, "Forget number 9") and "Nothing was changed" in _say(data, "forget number 9")
    assert _say(data, "forget pineapple") is None  # not saved memory: other handlers decide


def test_secret_value_refused_and_hidden(mem) -> None:
    data, store, _ = mem
    out = _say(data, "change my coffee to my password is hunter2")
    assert "can't store passwords" in out
    assert store.get_preference("coffee").value == "oat flat white"
    store.set_preference("wifi", "password is swordfish")
    shown = _say(data, "What do you remember about me?")
    assert "swordfish" not in shown and "(hidden)" in shown


def test_correct_person_asks_which_field_when_ambiguous(mem) -> None:
    data, _, backend = mem
    upsert_person(backend, name="Maya", how_you_know="school")
    _say(data, "change maya to cousin")
    out = _say(data, "yes")
    assert "relationship" in out and "Nothing was changed" in out


def test_flag_off_does_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "0")
    assert _say(tmp_path, "What do you remember about me?") is None


def test_unrelated_forget_falls_through_to_existing_handlers(mem) -> None:
    data, _, _ = mem
    assert _say(data, "forget about Maya") == "Forgot Maya."  # existing person handler, unchanged


def test_hea677_explicit_forget_removes_only_confirmed_preference(mem, monkeypatch) -> None:
    data, store, backend = mem
    monkeypatch.setenv("HEARTH_NB_EXPLICIT_PREFERENCE_FORGET_ENABLED", "1")
    store.set_preference("seat", "aisle seats")
    save_note(backend, body="The group prefers aisle seats", source_message_id=None, source_chat_id=None)

    assert "seat: aisle seats" in _say(data, "What do you remember about me?")
    ask = _say(data, "forget that I prefer aisle seats") or ""
    assert "Forget this: seat: aisle seats" in ask and "Reply yes or no" in ask
    assert store.get_preference("seat").value == "aisle seats"
    assert _say(data, "yes", chat="c2") is None
    assert store.get_preference("seat").value == "aisle seats"

    assert "Forgot: seat: aisle seats" in _say(data, "yes")
    assert store.get_preference("seat") is None
    assert store.get_preference("coffee").value == "oat flat white"
    review = _say(data, "What do you remember about me?")
    assert "seat: aisle seats" not in review
    assert "coffee: oat flat white" in review
    assert "note: The group prefers aisle seats" in review


def test_hea677_ambiguous_preference_leaves_all_matches_saved(mem, monkeypatch) -> None:
    data, store, _ = mem
    monkeypatch.setenv("HEARTH_NB_EXPLICIT_PREFERENCE_FORGET_ENABLED", "1")
    store.set_preference("seat", "aisle seats")
    store.set_preference("theater_seat", "aisle seats")

    out = _say(data, "forget that I prefer aisle seats") or ""
    assert "Which one" in out and "Nothing was changed" in out
    assert "2. seat: aisle seats" in out and "3. theater seat: aisle seats" in out
    assert _say(data, "yes") is None
    assert store.get_preference("seat").value == "aisle seats"
    assert store.get_preference("theater_seat").value == "aisle seats"
    review = _say(data, "What do you remember about me?")
    assert "2. seat: aisle seats" in review and "3. theater seat: aisle seats" in review


def test_hea677_flag_off_blocks_proposal_and_pending_removal(mem, monkeypatch) -> None:
    data, store, _ = mem
    flag = "HEARTH_NB_EXPLICIT_PREFERENCE_FORGET_ENABLED"
    command = "forget that I prefer aisle seats"
    store.set_preference("seat", "aisle seats")

    monkeypatch.delenv(flag, raising=False)
    assert _say(data, command) is None
    assert _say(data, "yes") is None

    monkeypatch.setenv(flag, "1")
    assert "Reply yes or no" in (_say(data, command) or "")
    monkeypatch.setenv(flag, "0")
    assert "turned off" in _say(data, "yes")
    assert _say(data, command) is None
    assert store.get_preference("seat").value == "aisle seats"
    assert "seat: aisle seats" in _say(data, "What do you remember about me?")

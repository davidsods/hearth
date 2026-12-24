"""HEA-429: numbered memory view, correct and forget one item."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.approval_prompt import approval_summary_for_gated_tool
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.notebook.runtime import notebook_backend_from_env
from hearth_nb.notebook.store import list_active_notes, save_note, upsert_person
from hearth_nb.tools.memory_review import memory_review_tools


@pytest.fixture()
def mem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    store = hearth_db_store(tmp_path)
    store.set_preference("coffee", "oat flat white")
    store.set_preference("seat", "aisle")
    backend = notebook_backend_from_env(tmp_path)
    upsert_person(backend, name="Maya", relationship="sister")
    upsert_person(backend, name="Mark", relationship="neighbor")
    save_note(backend, body="Parking code is on the fridge", source_message_id=None, source_chat_id=None)
    return store, backend


def _tool(name: str):
    return next(t for t in memory_review_tools() if t.name == name)


def _run(name: str, **kw) -> str:
    return str(asyncio.run(_tool(name).execute(**kw)))


def test_review_lists_everything_numbered(mem) -> None:
    out = _run("review_memory")
    assert "1. coffee: oat flat white" in out
    assert "2. seat: aisle" in out
    assert "3. Mark: your neighbor" in out
    assert "4. Maya: your sister" in out
    assert "5. note: Parking code is on the fridge" in out


def test_empty_memory_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "1")
    assert "don't have anything saved" in _run("review_memory")


def test_correct_changes_only_that_item_and_recall_returns_new_value(mem) -> None:
    store, _ = mem
    out = _run("correct_memory", item="coffee", new_value="decaf")
    assert "Was: coffee: oat flat white" in out and "Now: coffee: decaf" in out
    assert store.get_preference("coffee").value == "decaf"
    assert store.get_preference("seat").value == "aisle"
    assert "1. coffee: decaf" in _run("review_memory")


def test_forget_by_number_removes_only_that_item(mem) -> None:
    store, backend = mem
    out = _run("forget_memory", item="2")
    assert "Forgot: seat: aisle" in out
    assert store.get_preference("seat") is None
    assert store.get_preference("coffee") is not None
    assert len(list_active_notes(backend)) == 1
    assert "Maya" in _run("review_memory")


def test_forget_person_and_note(mem) -> None:
    _, backend = mem
    assert "Forgot: Maya" in _run("forget_memory", item="Maya")
    assert "Forgot: note:" in _run("forget_memory", item="parking")
    assert list_active_notes(backend) == []
    assert "Maya" not in _run("review_memory")


def test_ambiguous_name_asks_and_changes_nothing(mem) -> None:
    store, _ = mem
    out = _run("forget_memory", item="Ma")
    assert "Which one" in out and "Mark" in out and "Maya" in out and "Nothing was changed" in out
    assert "Maya" in _run("review_memory") and "Mark" in _run("review_memory")


def test_nothing_matched_is_honest(mem) -> None:
    assert "Nothing matched" in _run("forget_memory", item="pineapple")
    assert "no number 9" in _run("forget_memory", item="9")
    assert len(_run("review_memory").splitlines()) == 7


def test_secret_value_refused_and_hidden(mem) -> None:
    store, _ = mem
    assert "can't store passwords" in _run("correct_memory", item="coffee", new_value="my password is hunter2")
    assert store.get_preference("coffee").value == "oat flat white"
    store.set_preference("wifi", "password is swordfish")
    shown = _run("review_memory")
    assert "swordfish" not in shown and "(hidden)" in shown


def test_correct_person_asks_which_field_when_ambiguous(mem) -> None:
    _, backend = mem
    upsert_person(backend, name="Maya", how_you_know="school")
    out = _run("correct_memory", item="Maya", new_value="cousin")
    assert "relationship" in out and "Nothing was changed" in out
    done = _run("correct_memory", item="Maya", new_value="cousin", field="relationship")
    assert "Now: Maya: your cousin" in done


def test_approval_summary_shows_what_will_change(mem) -> None:
    forget = approval_summary_for_gated_tool("forget_memory", {"item": "2"})
    assert forget == "Forget this: seat: aisle? yes/no"
    change = approval_summary_for_gated_tool("correct_memory", {"item": "coffee", "new_value": "decaf"})
    assert "coffee: oat flat white" in change and "To: decaf" in change


def test_flag_off_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_NOTES_ENABLED", "0")
    assert "disabled" in _run("review_memory")

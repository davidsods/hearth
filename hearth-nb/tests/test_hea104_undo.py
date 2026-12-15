"""HEA-104: action journal undo (hermetic, asyncio.run)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hearth_nb.action_journal import (
    _MSG_NOTHING,
    _MSG_UNSEND,
    journal_store,
    record_non_undoable,
    record_preference_save,
    reset_journal_store_for_tests,
    undo_enabled,
    undo_newest_action,
)
from hearth_nb.document_memory import HearthDbStore, hearth_db_store
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.lists.runtime import get_lists_store, reset_lists_store_for_tests
from hearth_nb.preference_turn import forget_preference_tool_result, save_preference_tool_result
from hearth_nb.reminders.runtime import (
    ParsedDue,
    ReminderTurnContext,
    ReminderService,
    nb_reminders_enabled,
    reset_reminder_service_for_tests,
    set_reminder_turn_context,
)
from hearth_nb.tools.lists import named_list_tools
from hearth_nb.undo_turn import try_undo_turn_reply, user_message_requests_undo


@pytest.fixture(autouse=True)
def _clean_stores() -> None:
    reset_journal_store_for_tests()
    reset_lists_store_for_tests()
    reset_reminder_service_for_tests()
    yield
    reset_journal_store_for_tests()
    reset_lists_store_for_tests()
    reset_reminder_service_for_tests()


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    db = tmp_path / "hearth.db"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(db))
    return db


def test_undo_phrases_and_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    assert user_message_requests_undo("undo")
    assert user_message_requests_undo("undo that")
    assert user_message_requests_undo("Never mind, undo it")
    assert classify_turn_intent("undo that") == TurnIntent.UNDO


def test_flag_off_no_intent_or_reply(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    monkeypatch.delenv("HEARTH_NB_UNDO_ENABLED", raising=False)
    assert not undo_enabled()
    assert classify_turn_intent("undo") != TurnIntent.UNDO
    assert try_undo_turn_reply("undo", chat_id="1") is None


def test_preference_save_undo_restores_prior(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    mem = HearthDbStore(db)
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="c1", user_turn_text="remember red", source_message_id="m1")
    )
    mem.set_preference("favorite_color", "blue", source="user")
    body = save_preference_tool_result(
        mem, key="favorite_color", value="red", source="user", user_turn_text="remember red"
    )
    assert body.startswith("Saved preference")
    assert mem.get_preference("favorite_color").value == "red"
    reply = undo_newest_action(chat_id="c1", source_message_id="u1", data_dir=tmp_path / "data")
    assert "restored preference favorite_color=blue" in reply
    assert mem.get_preference("favorite_color").value == "blue"


def test_preference_save_undo_removes_when_new(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    mem = HearthDbStore(db)
    set_reminder_turn_context(ReminderTurnContext(chat_id="c1", user_turn_text="", source_message_id="m2"))
    save_preference_tool_result(mem, key="tea", value="oolong", user_turn_text="remember oolong")
    assert mem.get_preference("tea") is not None
    reply = undo_newest_action(chat_id="c1", data_dir=tmp_path / "data")
    assert "removed saved preference tea" in reply
    assert mem.get_preference("tea") is None


def test_forget_undo_restores(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    mem = HearthDbStore(db)
    mem.set_preference("city", "Paris", source="user")
    set_reminder_turn_context(ReminderTurnContext(chat_id="c1", user_turn_text="", source_message_id="m3"))
    forget_preference_tool_result(mem, key="city")
    assert mem.get_preference("city") is None
    reply = undo_newest_action(chat_id="c1", data_dir=tmp_path / "data")
    assert "restored preference city=Paris" in reply
    assert mem.get_preference("city").value == "Paris"


def test_list_add_remove_clear_undo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    add = next(t for t in named_list_tools() if t.name == "add_to_list")
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="9", user_turn_text="", source_message_id="l-add")
    )
    asyncio.run(add.execute(list_name="groceries", items=["milk", "eggs"]))
    undo_add = undo_newest_action(chat_id="9", data_dir=tmp_path / "data")
    assert "removed 2 item(s) from groceries" in undo_add.lower()

    set_reminder_turn_context(
        ReminderTurnContext(chat_id="9", user_turn_text="", source_message_id="l-add2")
    )
    asyncio.run(add.execute(list_name="groceries", items=["bread"]))
    rem = next(t for t in named_list_tools() if t.name == "remove_from_list")
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="9", user_turn_text="", source_message_id="l-rem")
    )
    asyncio.run(rem.execute(list_name="groceries", items=["bread"]))
    undo_rem = undo_newest_action(chat_id="9", data_dir=tmp_path / "data")
    assert "put back" in undo_rem.lower()

    set_reminder_turn_context(
        ReminderTurnContext(chat_id="9", user_turn_text="", source_message_id="l-add3")
    )
    asyncio.run(add.execute(list_name="groceries", items=["a", "b"]))
    clear = next(t for t in named_list_tools() if t.name == "clear_list")
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="9", user_turn_text="", source_message_id="l-clear")
    )
    asyncio.run(clear.execute(list_name="groceries"))
    undo_clear = undo_newest_action(chat_id="9", data_dir=tmp_path / "data")
    assert "restored" in undo_clear.lower() and "groceries" in undo_clear.lower()


def test_undo_grocery_list_add_preserves_same_item_in_groceries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    store = get_lists_store()
    store.add_items(chat_id="9", list_name="groceries", items=["Milk"])
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="9", user_turn_text="", source_message_id="l-add-grocery")
    )
    add = next(t for t in named_list_tools() if t.name == "add_to_list")
    assert "Added 1" in str(asyncio.run(add.execute(list_name="grocery", items=["milk"])))

    undo = undo_newest_action(chat_id="9", data_dir=tmp_path / "data")

    assert "removed 1 item(s) from grocery" in undo.lower()
    assert store.items_for_list(chat_id="9", list_name="groceries")[0] == ["Milk"]


@pytest.mark.parametrize("list_name, other_name", [("grocery", "groceries"), ("groceries", "grocery")])
@pytest.mark.parametrize(
    "tool_name, arguments, expected_undo",
    [
        ("remove_from_list", {"items": ["milk", "Eggs"]}, "put back"),
        ("clear_list", {}, "restored"),
    ],
)
def test_undo_grocery_list_mutation_preserves_alias_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    list_name: str,
    other_name: str,
    tool_name: str,
    arguments: dict[str, list[str]],
    expected_undo: str,
) -> None:
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    store = get_lists_store()
    store.add_items(chat_id="9", list_name=other_name, items=["Eggs"])
    store.add_items(chat_id="9", list_name=list_name, items=["Milk"])
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="9", user_turn_text="", source_message_id="l-mutate-grocery")
    )
    tool = next(t for t in named_list_tools() if t.name == tool_name)
    assert "1 item(s)" in str(asyncio.run(tool.execute(list_name=list_name, **arguments)))
    assert store.items_for_list(chat_id="9", list_name=list_name)[0] == ["Eggs"]

    undo = undo_newest_action(chat_id="9", data_dir=tmp_path / "data")

    assert f"{expected_undo} 1 item(s)" in undo.lower()
    assert undo.endswith(f"{list_name}.")
    assert store.items_for_list(chat_id="9", list_name=list_name, exact=True)[0] == ["Milk"]
    assert store.items_for_list(chat_id="9", list_name=other_name, exact=True)[0] == ["Eggs"]
    assert store.items_for_list(chat_id="9", list_name=list_name)[0] == ["Eggs", "Milk"]


def test_double_undo_and_nothing_left(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    mem = HearthDbStore(db)
    set_reminder_turn_context(ReminderTurnContext(chat_id="c1", user_turn_text="x"))
    save_preference_tool_result(mem, key="a", value="1", user_turn_text="remember 1")
    save_preference_tool_result(mem, key="b", value="2", user_turn_text="remember 2")
    first = undo_newest_action(chat_id="c1", data_dir=tmp_path / "data")
    second = undo_newest_action(chat_id="c1", data_dir=tmp_path / "data")
    third = undo_newest_action(chat_id="c1", data_dir=tmp_path / "data")
    assert "removed saved preference b" in first or "restored" in first
    assert "a" in second
    assert third == _MSG_NOTHING


def test_no_inverse_blocks_with_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    mem = HearthDbStore(tmp_path / "hearth.db")
    mem.set_preference("z", "val", source="user")
    record_preference_save(
        chat_id="c1", key="z", prior=None, data_dir=tmp_path / "data"
    )
    record_non_undoable(
        chat_id="c1", action_type="send_outbound_message", forward={"summary": "hi"}
    )
    assert undo_newest_action(chat_id="c1", data_dir=tmp_path / "data") == _MSG_UNSEND
    assert mem.get_preference("z") is not None
    second = undo_newest_action(chat_id="c1", data_dir=tmp_path / "data")
    assert "removed saved preference z" in second


def test_idempotent_undo_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    mem = HearthDbStore(db)
    set_reminder_turn_context(ReminderTurnContext(chat_id="c1", user_turn_text="x"))
    save_preference_tool_result(mem, key="only", value="one", user_turn_text="remember one")
    first = undo_newest_action(chat_id="c1", source_message_id="retry-1", data_dir=tmp_path / "data")
    second = undo_newest_action(chat_id="c1", source_message_id="retry-1", data_dir=tmp_path / "data")
    assert first == second
    assert mem.get_preference("only") is None


def test_reminder_create_cancel_undo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert nb_reminders_enabled()
    svc = ReminderService(tmp_path / "data")
    due = ParsedDue(
        due_at_utc=datetime.now(timezone.utc) + timedelta(hours=2),
        display_local="soon",
    )

    async def _run() -> None:
        row, msg = await svc.create(
            chat_id="1",
            source_message_id="r-create",
            text="call mom",
            due=due,
            tz="UTC",
        )
        assert msg.startswith("Reminder set")
        from hearth_nb.action_journal import record_reminder_create

        record_reminder_create(chat_id="1", reminder=row, source_message_id="r-create")
        undo_create = undo_newest_action(chat_id="1", data_dir=tmp_path / "data")
        assert "canceled reminder" in undo_create.lower()
        assert svc.store.get(row.id).status == "canceled"

    asyncio.run(_run())


def test_forward_action_idempotent_by_source_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    store = journal_store(tmp_path / "data")
    a = store.record(
        chat_id="1",
        action_type="preference_save",
        forward={"key": "k"},
        inverse={"key": "k", "prior": None},
        source_message_id="dup-write",
    )
    b = store.record(
        chat_id="1",
        action_type="preference_save",
        forward={"key": "k2"},
        inverse={"key": "k2", "prior": None},
        source_message_id="dup-write",
    )
    assert a is not None and b == a


def test_undo_shortcut_uses_settings_data_dir_without_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Live daemons may not export HEARTH_DATA_DIR; undo must target the settings dir."""
    from types import SimpleNamespace

    from hearth_nb.turn.undo_shortcut import complete_undo_immediate_reply

    data = tmp_path / "configured"  # deliberately not cwd/data
    data.mkdir()
    cwd = tmp_path / "cwd"
    (cwd / "data").mkdir(parents=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    # Write phase: env points the journal/memory at the configured dir.
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    mem = hearth_db_store(data)
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="c1", user_turn_text="x", source_message_id="m1")
    )
    save_preference_tool_result(
        mem, key="favorite_color", value="teal", source="agent", user_turn_text="favorite color teal"
    )
    set_reminder_turn_context(None)
    # Undo phase: no env; only settings.data_dir identifies the right store.
    monkeypatch.delenv("HEARTH_DATA_DIR", raising=False)
    out = complete_undo_immediate_reply(
        "undo that",
        settings=SimpleNamespace(data_dir=data),
        history=None,
        chat_id="c1",
        source_message_id="m2",
    )
    assert out is not None and "removed saved preference" in out.lower()
    assert mem.get_preference("favorite_color") is None

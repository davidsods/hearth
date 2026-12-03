"""HEA-41 user memory store and deterministic turns."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.memory import MemoryStore
from hearth_daemon.memory_turn import try_handle_memory_turn
from hearth_daemon.user_memory_store import (
    forget_all_user_memories,
    list_active_user_memories,
    recall_memories_for_prompt,
    save_user_memory,
)


def test_memory_persists_across_restart(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    with MemoryStore(db) as store:
        mem, err = save_user_memory(
            store,
            memory_key="diet",
            value="vegetarian",
            topic="food",
            user_turn_text="I'm vegetarian",
        )
        assert err is None and mem is not None
        assert mem.source_message_id is None

    with MemoryStore(db) as store2:
        active = store2.list_active_user_memories()
        assert len(active) == 1
        assert active[0].value == "vegetarian"


def test_value_must_appear_in_user_words(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        _mem, err = save_user_memory(
            store,
            memory_key="diet",
            value="vegan",
            user_turn_text="I'm vegetarian",
        )
        assert err is not None
        assert store.list_active_user_memories() == []


def test_correction_supersedes_old_fact(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        save_user_memory(
            store,
            memory_key="location",
            value="Portland",
            user_turn_text="I live in Portland",
        )
        msg = store.append_message("c1", "user", "actually I moved to Austin")
        out = try_handle_memory_turn(
            store, chat_id="c1", user_text=msg.content, last_user_message=msg
        )
        assert out is not None and out.skip_agent
        active = list_active_user_memories(store)
        assert len(active) == 1
        assert active[0].value == "Austin"


def test_forget_that_drops_latest(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        save_user_memory(store, memory_key="diet", value="vegetarian", user_turn_text="I'm vegetarian")
        msg = store.append_message("c1", "user", "forget that")
        out = try_handle_memory_turn(
            store, chat_id="c1", user_text=msg.content, last_user_message=msg
        )
        assert out is not None
        assert list_active_user_memories(store) == []


def test_sensitive_allergy_asks_first(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        msg = store.append_message("c1", "user", "I'm allergic to peanuts")
        out = try_handle_memory_turn(
            store, chat_id="c1", user_text=msg.content, last_user_message=msg
        )
        assert out is not None
        assert "yes or no" in out.reply.lower()
        assert list_active_user_memories(store) == []


def test_natural_diet_auto_save(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        msg = store.append_message("c1", "user", "I'm vegetarian")
        out = try_handle_memory_turn(
            store, chat_id="c1", user_text=msg.content, last_user_message=msg
        )
        assert out is not None and out.skip_agent
        assert "got it" in out.reply.lower()
        assert list_active_user_memories(store)[0].value == "vegetarian"


def test_what_do_you_remember(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        save_user_memory(
            store,
            memory_key="sister",
            value="Maya",
            user_turn_text="my sister is Maya",
        )
        msg = store.append_message("c1", "user", "What do you remember about me?")
        out = try_handle_memory_turn(
            store, chat_id="c1", user_text=msg.content, last_user_message=msg
        )
        assert out is not None
        assert "Maya" in out.reply


def test_fts_recall_finds_allergy_for_snack_question(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        save_user_memory(
            store,
            memory_key="allergy",
            value="allergic to peanuts",
            topic="health",
            user_turn_text="I'm allergic to peanuts",
        )
        recalled = recall_memories_for_prompt(store, query_text="suggest a snack")
        assert any("peanut" in m.value for m in recalled)


def test_forget_everything_requires_yes(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        save_user_memory(store, memory_key="diet", value="vegetarian", user_turn_text="I'm vegetarian")
        msg = store.append_message("c1", "user", "forget everything")
        out = try_handle_memory_turn(
            store, chat_id="c1", user_text=msg.content, last_user_message=msg
        )
        assert out is not None and "yes" in out.reply.lower()
        yes = store.append_message("c1", "user", "yes")
        out2 = try_handle_memory_turn(
            store, chat_id="c1", user_text=yes.content, last_user_message=yes
        )
        assert out2 is not None
        assert list_active_user_memories(store) == []


def test_password_refused(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as store:
        msg = store.append_message("c1", "user", "my password is hunter2")
        out = try_handle_memory_turn(
            store, chat_id="c1", user_text=msg.content, last_user_message=msg
        )
        assert out is not None
        assert "can't store" in out.reply.lower()
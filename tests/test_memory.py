"""Preference + thread memory persistence across store restarts."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.memory import MemoryStore


def test_preference_persists_across_restart(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"

    with MemoryStore(db) as store:
        store.set_preference("preferred_name", "David", source="user")
        store.set_preference("tone", "concise", source="agent")
        assert store.get_preference("preferred_name") is not None
        assert store.get_preference("preferred_name").value == "David"  # type: ignore[union-attr]

    # Simulate daemon restart: new connection to the same SQLite file.
    with MemoryStore(db) as store2:
        prefs = {p.key: p.value for p in store2.list_preferences()}
        assert prefs["preferred_name"] == "David"
        assert prefs["tone"] == "concise"
        assert "Known preferences" not in store2.format_preferences_block()
        assert "preferred_name: David" in store2.format_preferences_block()


def test_thread_messages_round_trip(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    with MemoryStore(db) as store:
        store.append_message("chat-1", "user", "hello")
        store.append_message("chat-1", "assistant", "hi there")
        store.append_message("chat-2", "user", "other thread")

        recent = store.get_recent_messages("chat-1", limit=10)
        assert len(recent) == 2
        assert recent[0].role == "user"
        assert recent[0].content == "hello"
        assert recent[1].role == "assistant"
        assert recent[1].content == "hi there"
        assert store.get_recent_messages("chat-2")[0].content == "other thread"


def test_set_preference_rejects_empty_value(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    with MemoryStore(db) as store:
        with pytest.raises(ValueError, match="value must not be empty"):
            store.set_preference("tone", "  ")
        with pytest.raises(ValueError, match="key must not be empty"):
            store.set_preference("  ", "ok")


def test_preference_upsert(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    with MemoryStore(db) as store:
        store.set_preference("timezone", "UTC")
        store.set_preference("timezone", "America/Los_Angeles")
        fact = store.get_preference("timezone")
        assert fact is not None
        assert fact.value == "America/Los_Angeles"
        assert len(store.list_preferences()) == 1

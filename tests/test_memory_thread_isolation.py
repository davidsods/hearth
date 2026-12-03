"""SQLite thread rows are scoped per chat_id."""

from __future__ import annotations

from hearth_daemon.memory import MemoryStore


def test_recent_messages_never_cross_chat_ids(tmp_path) -> None:
    db = tmp_path / "hearth.db"
    with MemoryStore(db) as memory:
        memory.append_message("chat-a", "user", "secret-only-in-a")
        memory.append_message("chat-a", "assistant", "ack-a")
        memory.append_message("chat-b", "user", "only-b")
        a = memory.get_recent_messages("chat-a", limit=10)
        b = memory.get_recent_messages("chat-b", limit=10)
        assert len(a) == 2
        assert len(b) == 1
        assert all("secret-only-in-a" in m.content or "ack-a" in m.content for m in a)
        assert "secret-only-in-a" not in b[0].content
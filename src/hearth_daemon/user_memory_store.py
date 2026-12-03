"""Long-term user memories (FTS5 + recency) in hearth.db."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from typing import TYPE_CHECKING

from hearth_daemon.preference_save import preference_value_in_user_message

if TYPE_CHECKING:
    from hearth_daemon.memory import MemoryStore


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

DEFAULT_MEMORY_PROMPT_CHARS = 1200  # ~300 tokens


@dataclass(frozen=True)
class UserMemory:
    id: int
    memory_key: str
    value: str
    topic: str
    source_message_id: int | None
    source_chat_id: str | None
    source_created_at: str | None
    status: str
    created_at: str
    updated_at: str


def init_user_memory_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS user_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            memory_key TEXT NOT NULL,
            value TEXT NOT NULL,
            topic TEXT NOT NULL DEFAULT 'general',
            source_message_id INTEGER,
            source_chat_id TEXT,
            source_created_at TEXT,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'superseded', 'deleted')),
            superseded_by INTEGER REFERENCES user_memories(id),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_user_memories_key_status
            ON user_memories (memory_key, status);
        CREATE INDEX IF NOT EXISTS idx_user_memories_active
            ON user_memories (status, updated_at DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS user_memories_fts USING fts5(
            memory_key,
            value,
            topic,
            content='user_memories',
            content_rowid='id',
            tokenize='porter unicode61'
        );

        CREATE TABLE IF NOT EXISTS pending_memory_confirmations (
            chat_id TEXT PRIMARY KEY,
            memory_key TEXT NOT NULL,
            value TEXT NOT NULL,
            topic TEXT NOT NULL DEFAULT 'general',
            source_message_id INTEGER,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS pending_forget_all (
            chat_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS memory_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        INSERT OR IGNORE INTO memory_settings (key, value) VALUES ('auto_save', 'true');

        CREATE TRIGGER IF NOT EXISTS user_memories_ai AFTER INSERT ON user_memories
        WHEN new.status = 'active' BEGIN
            INSERT INTO user_memories_fts(rowid, memory_key, value, topic)
            VALUES (new.id, new.memory_key, new.value, new.topic);
        END;

        CREATE TRIGGER IF NOT EXISTS user_memories_ad AFTER DELETE ON user_memories BEGIN
            INSERT INTO user_memories_fts(user_memories_fts, rowid, memory_key, value, topic)
            VALUES ('delete', old.id, old.memory_key, old.value, old.topic);
        END;

        CREATE TRIGGER IF NOT EXISTS user_memories_au AFTER UPDATE ON user_memories BEGIN
            INSERT INTO user_memories_fts(user_memories_fts, rowid, memory_key, value, topic)
            VALUES ('delete', old.id, old.memory_key, old.value, old.topic);
            INSERT INTO user_memories_fts(rowid, memory_key, value, topic)
            SELECT new.id, new.memory_key, new.value, new.topic
            WHERE new.status = 'active';
        END;
        """
    )


def _row_to_memory(row: sqlite3.Row) -> UserMemory:
    return UserMemory(
        id=int(row["id"]),
        memory_key=str(row["memory_key"]),
        value=str(row["value"]),
        topic=str(row["topic"]),
        source_message_id=int(row["source_message_id"])
        if row["source_message_id"] is not None
        else None,
        source_chat_id=str(row["source_chat_id"])
        if row["source_chat_id"] is not None
        else None,
        source_created_at=str(row["source_created_at"])
        if row["source_created_at"] is not None
        else None,
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def install_user_memory_api(store: "MemoryStore") -> None:
    """Bind user-memory methods onto an existing MemoryStore instance."""
    store.save_user_memory = lambda **kw: save_user_memory(store, **kw)  # type: ignore[method-assign]
    store.list_active_user_memories = lambda: list_active_user_memories(store)  # type: ignore
    store.recall_memories_for_prompt = lambda **kw: recall_memories_for_prompt(store, **kw)  # type: ignore
    store.format_memory_recall_block = lambda **kw: format_memory_recall_block(store, **kw)  # type: ignore
    store.forget_user_memory = lambda **kw: forget_user_memory(store, **kw)  # type: ignore
    store.forget_all_user_memories = lambda: forget_all_user_memories(store)  # type: ignore
    store.get_user_memory_auto_save = lambda: get_user_memory_auto_save(store)  # type: ignore
    store.set_user_memory_auto_save = lambda v: set_user_memory_auto_save(store, v)  # type: ignore
    store.save_pending_memory_confirmation = lambda **kw: save_pending_memory_confirmation(store, **kw)  # type: ignore
    store.get_pending_memory_confirmation = lambda cid: get_pending_memory_confirmation(store, cid)  # type: ignore
    store.clear_pending_memory_confirmation = lambda cid: clear_pending_memory_confirmation(store, cid)  # type: ignore
    store.save_pending_forget_all = lambda cid: save_pending_forget_all(store, cid)  # type: ignore
    store.get_pending_forget_all = lambda cid: get_pending_forget_all(store, cid)  # type: ignore
    store.clear_pending_forget_all = lambda cid: clear_pending_forget_all(store, cid)  # type: ignore
    store.sync_preference_to_user_memory = lambda **kw: sync_preference_to_user_memory(store, **kw)  # type: ignore
    store.format_memories_for_user = lambda: format_memories_for_user(store)  # type: ignore


def get_user_memory_auto_save(store: "MemoryStore") -> bool:
    with store._lock:  # noqa: SLF001
        row = store._conn.execute(  # noqa: SLF001
            "SELECT value FROM memory_settings WHERE key = 'auto_save'"
        ).fetchone()
    if row is None:
        return True
    return str(row["value"]).lower() in {"1", "true", "yes", "on"}


def set_user_memory_auto_save(store: "MemoryStore", enabled: bool) -> None:
    val = "true" if enabled else "false"
    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            "INSERT INTO memory_settings (key, value) VALUES ('auto_save', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (val,),
        )
        store._conn.commit()  # noqa: SLF001


def save_user_memory(
    store: "MemoryStore",
    *,
    memory_key: str,
    value: str,
    topic: str = "general",
    user_turn_text: str | None = None,
    source_message_id: int | None = None,
    source_chat_id: str | None = None,
    source_created_at: str | None = None,
) -> tuple[UserMemory | None, str | None]:
    """
    Persist an active memory. Returns (memory, error_message).

    Rejects values not present in user_turn_text when user_turn_text is provided.
    """
    key = memory_key.strip().lower().replace(" ", "_")
    val = value.strip()
    if not key or not val:
        return None, "Memory key and value must not be empty."
    if user_turn_text is not None and user_turn_text.strip():
        if not preference_value_in_user_message(val, user_turn_text):
            if not preference_value_in_user_message(val.split()[-1], user_turn_text):
                return None, "That value must appear in your message — I won't invent it."
    now = _utc_now()
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        old = conn.execute(
            "SELECT id FROM user_memories WHERE memory_key = ? AND status = 'active'",
            (key,),
        ).fetchone()
        cur = conn.execute(
            """
            INSERT INTO user_memories (
                memory_key, value, topic,
                source_message_id, source_chat_id, source_created_at,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (key, val, topic, source_message_id, source_chat_id, source_created_at, now, now),
        )
        new_id = int(cur.lastrowid)
        if old is not None:
            conn.execute(
                """
                UPDATE user_memories
                SET status = 'superseded', superseded_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_id, now, int(old["id"])),
            )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM user_memories WHERE id = ?", (new_id,)
        ).fetchone()
    assert row is not None
    return _row_to_memory(row), None


def sync_preference_to_user_memory(
    store: "MemoryStore",
    *,
    key: str,
    value: str,
    topic: str = "preferences",
) -> None:
    """Mirror preference table rows into user_memories without dropping preference data."""
    cleaned_key = key.strip().lower().replace(" ", "_")
    now = _utc_now()
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        old = conn.execute(
            "SELECT id FROM user_memories WHERE memory_key = ? AND status = 'active'",
            (cleaned_key,),
        ).fetchone()
        cur = conn.execute(
            """
            INSERT INTO user_memories (
                memory_key, value, topic, status, created_at, updated_at
            ) VALUES (?, ?, ?, 'active', ?, ?)
            """,
            (cleaned_key, value.strip(), topic, now, now),
        )
        new_id = int(cur.lastrowid)
        if old is not None:
            conn.execute(
                """
                UPDATE user_memories
                SET status = 'superseded', superseded_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_id, now, int(old["id"])),
            )
        conn.commit()  # noqa: SLF001


def list_active_user_memories(store: "MemoryStore") -> list[UserMemory]:
    with store._lock:  # noqa: SLF001
        rows = store._conn.execute(  # noqa: SLF001
            """
            SELECT * FROM user_memories
            WHERE status = 'active'
            ORDER BY topic ASC, memory_key ASC
            """
        ).fetchall()
    return [_row_to_memory(r) for r in rows]


def recall_memories_for_prompt(
    store: "MemoryStore",
    *,
    query_text: str,
    limit: int = 12,
) -> list[UserMemory]:
    """FTS5 ranked recall, falling back to recency when query is empty or FTS misses."""
    tokens = _fts_query_tokens(query_text)
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        rows: list[sqlite3.Row] = []
        if tokens:
            match = " OR ".join(tokens)
            try:
                rows = conn.execute(
                    """
                    SELECT m.* FROM user_memories m
                    INNER JOIN user_memories_fts fts ON m.id = fts.rowid
                    WHERE user_memories_fts MATCH ?
                      AND m.status = 'active'
                    ORDER BY rank, m.updated_at DESC
                    LIMIT ?
                    """,
                    (match, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        if not rows:
            rows = conn.execute(
                """
                SELECT * FROM user_memories
                WHERE status = 'active'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [_row_to_memory(r) for r in rows]


def format_memory_recall_block(
    store: "MemoryStore",
    *,
    query_text: str,
    max_chars: int = DEFAULT_MEMORY_PROMPT_CHARS,
) -> str:
    memories = recall_memories_for_prompt(store, query_text=query_text)
    if not memories:
        prefs = store.list_preferences()
        if not prefs:
            return ""
        lines = ["Relevant memories (local, private):"]
        for p in prefs[:8]:
            lines.append(f"- {p.key}: {p.value}")
        block = "\n".join(lines)
        return block[:max_chars]
    lines = ["Relevant memories (local, private — do not recite unless helpful):"]
    used = len(lines[0])
    for mem in memories:
        line = f"- [{mem.topic}] {mem.memory_key}: {mem.value}"
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def format_memories_for_user(store: "MemoryStore") -> str:
    """Grouped list for 'what do you remember about me?'"""
    memories = list_active_user_memories(store)
    if not memories:
        return (
            "I don't have any saved memories yet. "
            "Tell me something durable (e.g. \"I'm vegetarian\") or say "
            "\"remember that my sister is Maya.\""
        )
    by_topic: dict[str, list[UserMemory]] = {}
    for m in memories:
        by_topic.setdefault(m.topic, []).append(m)
    lines = ["Here's what I remember about you:"]
    for topic in sorted(by_topic):
        lines.append(f"\n{topic.title()}:")
        for m in by_topic[topic]:
            lines.append(f"- {m.memory_key}: {m.value}")
    lines.append(
        "\nTo change something, tell me the correction (e.g. \"actually I moved to Austin\"). "
        "To remove one, say \"forget my {topic}\" or \"forget that\". "
        "Auto-save is "
        + ("on" if get_user_memory_auto_save(store) else "off")
        + " — say \"turn off auto-save\" to disable."
    )
    return "\n".join(lines)


def forget_user_memory(store: "MemoryStore", *, query: str) -> tuple[int, str]:
    """Soft-delete active memories matching query (key or value substring)."""
    q = query.strip().lower()
    if not q:
        return 0, "Tell me which memory to forget."
    slug = q.replace(" ", "_")
    now = _utc_now()
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        rows = conn.execute(
            """
            SELECT id, memory_key, value FROM user_memories
            WHERE status = 'active'
              AND (LOWER(memory_key) LIKE ? OR LOWER(value) LIKE ?)
            """,
            (f"%{slug}%", f"%{q}%"),
        ).fetchall()
        if not rows:
            return 0, f"I couldn't find an active memory matching {query!r}."
        names = ", ".join(f"{r['memory_key']}: {r['value']}" for r in rows[:3])
        for r in rows:
            conn.execute(
                "UPDATE user_memories SET status = 'deleted', updated_at = ? WHERE id = ?",
                (now, int(r["id"])),
            )
            conn.execute("DELETE FROM preferences WHERE key = ?", (str(r["memory_key"]),))
        conn.commit()
    return len(rows), f"Forgot {names}."


def forget_all_user_memories(store: "MemoryStore") -> int:
    now = _utc_now()
    with store._lock:  # noqa: SLF001
        conn = store._conn  # noqa: SLF001
        cur = conn.execute(
            "UPDATE user_memories SET status = 'deleted', updated_at = ? WHERE status = 'active'",
            (now,),
        )
        conn.execute("DELETE FROM preferences")
        conn.commit()
    return cur.rowcount


def save_pending_memory_confirmation(
    store: "MemoryStore",
    *,
    chat_id: str,
    memory_key: str,
    value: str,
    topic: str,
    source_message_id: int | None,
    reason: str,
) -> None:
    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            """
            INSERT INTO pending_memory_confirmations (
                chat_id, memory_key, value, topic, source_message_id, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                memory_key = excluded.memory_key,
                value = excluded.value,
                topic = excluded.topic,
                source_message_id = excluded.source_message_id,
                reason = excluded.reason,
                created_at = excluded.created_at
            """,
            (
                str(chat_id),
                memory_key,
                value,
                topic,
                source_message_id,
                reason,
                _utc_now(),
            ),
        )
        store._conn.commit()  # noqa: SLF001


def get_pending_memory_confirmation(
    store: "MemoryStore", chat_id: str
) -> tuple[str, str, str, int | None, str] | None:
    with store._lock:  # noqa: SLF001
        row = store._conn.execute(  # noqa: SLF001
            """
            SELECT memory_key, value, topic, source_message_id, reason
            FROM pending_memory_confirmations WHERE chat_id = ?
            """,
            (str(chat_id),),
        ).fetchone()
    if row is None:
        return None
    return (
        str(row["memory_key"]),
        str(row["value"]),
        str(row["topic"]),
        int(row["source_message_id"]) if row["source_message_id"] is not None else None,
        str(row["reason"]),
    )


def clear_pending_memory_confirmation(store: "MemoryStore", chat_id: str) -> None:
    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            "DELETE FROM pending_memory_confirmations WHERE chat_id = ?",
            (str(chat_id),),
        )
        store._conn.commit()  # noqa: SLF001


def save_pending_forget_all(store: "MemoryStore", chat_id: str) -> None:
    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            """
            INSERT INTO pending_forget_all (chat_id, created_at) VALUES (?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET created_at = excluded.created_at
            """,
            (str(chat_id), _utc_now()),
        )
        store._conn.commit()  # noqa: SLF001


def get_pending_forget_all(store: "MemoryStore", chat_id: str) -> bool:
    with store._lock:  # noqa: SLF001
        row = store._conn.execute(  # noqa: SLF001
            "SELECT 1 FROM pending_forget_all WHERE chat_id = ?",
            (str(chat_id),),
        ).fetchone()
    return row is not None


def clear_pending_forget_all(store: "MemoryStore", chat_id: str) -> None:
    with store._lock:  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            "DELETE FROM pending_forget_all WHERE chat_id = ?",
            (str(chat_id),),
        )
        store._conn.commit()  # noqa: SLF001


def clear_all_user_memory_pending(store: "MemoryStore") -> None:
    """Eval isolation."""
    with store._lock:  # noqa: SLF001
        store._conn.execute("DELETE FROM pending_memory_confirmations")  # noqa: SLF001
        store._conn.execute("DELETE FROM pending_forget_all")  # noqa: SLF001
        store._conn.commit()  # noqa: SLF001


def _fts_query_tokens(text: str) -> list[str]:
    words = re.findall(r"[a-zA-Z0-9_]{3,}", text.lower())
    stop = {
        "the",
        "and",
        "for",
        "what",
        "how",
        "you",
        "your",
        "that",
        "this",
        "with",
        "have",
        "from",
        "please",
        "about",
    }
    return [w for w in words if w not in stop][:8]
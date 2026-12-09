"""SQLite named lists in unified ``hearth.db`` (stdlib only)."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.store.db import get_hearth_db, lookup_hearth_handle, open_hearth_connection, resolve_hearth_db_path

HEARTH_NB_LISTS_ENABLED_ENV = "HEARTH_NB_LISTS_ENABLED"
_LIST_NAME_ALIASES = (
    ("groceries", "grocery"),
    ("todo", "to-do", "to do"),
)


def nb_lists_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_LISTS_ENABLED_ENV)


def nb_named_list_read_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_NB_NAMED_LIST_READ_ENABLED")


def _list_key(name: str) -> str:
    return name.strip().lower()


class SQLiteNamedListsStore:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()
        shared = lookup_hearth_handle(self.path)
        if shared is not None:
            self._lock = shared.lock
            self._c = shared.conn
            self._shared = True
        else:
            self._c = open_hearth_connection(self.path)
            self._lock = threading.RLock()
            self._shared = False

    def close(self) -> None:
        if not self._shared:
            self._c.close()

    def grocery_turn_reply(self, chat_id: str, turn_id: str) -> str | None:
        with self._lock:
            if not self._c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='meal_grocery_turns' AND type='table'"
            ).fetchone():
                return None
            row = self._c.execute(
                "SELECT reply FROM meal_grocery_turns WHERE chat_id=? AND turn_id=?",
                (chat_id, turn_id),
            ).fetchone()
        return str(row["reply"]) if row else None

    def add_groceries_for_turn(
        self, chat_id: str, turn_id: str | None, items: list[str], preview: str
    ) -> str:
        """Commit the list and its retry receipt in the same transaction.

        Without a turn id (no real message id) nothing is deduplicated by receipt.
        """
        with self._lock, self._c:
            self._c.execute("BEGIN IMMEDIATE")
            if turn_id is None:
                added, _ = self._insert_items(chat_id, "groceries", items)
                summary = f"Added {added} item(s) to your grocery list." if added else (
                    "These items are already on your grocery list."
                )
                return f"{summary}\n\n{preview}"
            self._c.execute(
                "CREATE TABLE IF NOT EXISTS meal_grocery_turns (chat_id TEXT, turn_id TEXT, "
                "reply TEXT NOT NULL, PRIMARY KEY (chat_id, turn_id))"
            )
            prior = self.grocery_turn_reply(chat_id, turn_id)
            if prior is not None:
                return prior
            added, _ = self._insert_items(chat_id, "groceries", items)
            summary = f"Added {added} item(s) to your grocery list." if added else (
                "These items are already on your grocery list."
            )
            reply = f"{summary}\n\n{preview}"
            self._c.execute(
                "INSERT INTO meal_grocery_turns VALUES (?,?,?)", (chat_id, turn_id, reply)
            )
        return reply

    def add_items(self, *, chat_id: str, list_name: str, items: list[str]) -> tuple[int, str]:
        with self._lock, self._c:
            self._c.execute("BEGIN IMMEDIATE")
            return self._insert_items(chat_id, list_name, items)

    def _insert_items(self, chat_id: str, list_name: str, items: list[str]) -> tuple[int, str]:
        key = _list_key(list_name)
        label = list_name.strip() or key
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        added = 0
        with self._lock:
            for raw in items:
                text = raw.strip()
                if not text:
                    continue
                row = self._c.execute(
                    "SELECT 1 FROM list_items WHERE chat_id=? AND list_key=? "
                    "AND lower(item_text)=lower(?) LIMIT 1",
                    (str(chat_id), key, text),
                ).fetchone()
                if row:
                    continue
                self._c.execute(
                    "INSERT INTO list_items (chat_id,list_key,list_label,item_text,created_at) "
                    "VALUES (?,?,?,?,?)",
                    (str(chat_id), key, label, text, now),
                )
                added += 1
        return added, label

    def remove_items(self, *, chat_id: str, list_name: str, items: list[str]) -> tuple[int, str]:
        key = _list_key(list_name)
        removed = 0
        label = list_name.strip() or key
        with self._lock:
            for raw in items:
                text = raw.strip()
                if not text:
                    continue
                cur = self._c.execute(
                    "DELETE FROM list_items WHERE chat_id=? AND list_key=? AND lower(item_text)=lower(?)",
                    (str(chat_id), key, text),
                )
                removed += cur.rowcount
            self._c.commit()
        return removed, label

    def items_for_list(
        self, *, chat_id: str, list_name: str, resolve_aliases: bool = False
    ) -> tuple[list[str], str]:
        key = _list_key(list_name)
        keys = [key]
        if resolve_aliases:
            for aliases in _LIST_NAME_ALIASES:
                if key in aliases:
                    keys.extend(alias for alias in aliases if alias != key)
                    break
        with self._lock:
            for candidate in keys:
                rows = self._c.execute(
                    "SELECT item_text, list_label FROM list_items WHERE chat_id=? AND list_key=? "
                    "ORDER BY id",
                    (str(chat_id), candidate),
                ).fetchall()
                if rows:
                    return [str(row["item_text"]) for row in rows], str(rows[0]["list_label"])
        return [], list_name.strip() or key

    def clear_list(self, *, chat_id: str, list_name: str) -> tuple[int, str]:
        key = _list_key(list_name)
        with self._lock:
            row = self._c.execute(
                "SELECT list_label FROM list_items WHERE chat_id=? AND list_key=? LIMIT 1",
                (str(chat_id), key),
            ).fetchone()
            label = str(row["list_label"]) if row else (list_name.strip() or key)
            cur = self._c.execute(
                "DELETE FROM list_items WHERE chat_id=? AND list_key=?",
                (str(chat_id), key),
            )
            self._c.commit()
        return cur.rowcount, label


_STORE: SQLiteNamedListsStore | None = None


def lists_db_path() -> Path:
    data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return resolve_hearth_db_path(data_dir)


def get_lists_store() -> SQLiteNamedListsStore:
    global _STORE
    if _STORE is None:
        data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
        get_hearth_db(data_dir)
        _STORE = SQLiteNamedListsStore(lists_db_path())
    return _STORE


def reset_lists_store_for_tests() -> None:
    global _STORE
    if _STORE is not None:
        _STORE.close()
        _STORE = None


def format_list_for_model(items: list[str], *, list_label: str) -> str:
    if not items:
        return f"{list_label} is empty."
    safe_lines: list[str] = []
    for item in items:
        cleaned = sanitize_document_text(item)
        if cleaned:
            safe_lines.append(f"- {cleaned}")
    if not safe_lines:
        return f"{list_label} has no readable items after filtering."
    return f"{list_label} ({len(safe_lines)} item(s)):\n" + "\n".join(safe_lines)


LIST_TOOL_NAMES = frozenset({"add_to_list", "remove_from_list", "read_list", "clear_list"})
_LNAME = r"[\w][\w\s\-']{0,48}"
_RE_ADD = re.compile(rf"\badd\b.+?\bto\b\s+(?:my\s+)?(?:the\s+)?({_LNAME})\b", re.I)
_RE_REM = re.compile(rf"\bremove\b.+?\bfrom\b\s+(?:my\s+)?(?:the\s+)?({_LNAME})\b", re.I)
_RE_READ = re.compile(
    rf"(?:what(?:'s| is)\s+on\s+(?:my\s+)?|show\s+(?:my\s+)?|list\s+)(?:the\s+)?({_LNAME})(?:\s+list)?\??",
    re.I,
)
_RE_CLEAR = re.compile(rf"\b(?:clear|delete|empty)\s+(?:my\s+)?(?:the\s+)?({_LNAME})(?:\s+list)?\b", re.I)
# "my to-do list" and "my to-dos". Bare "to do" ("to do the dishes") is not a list.
_RE_TODO_LIST = re.compile(r"\bto[\s-]?dos\b|\bto[\s-]?do\s+list\b", re.I)
# Calendar reads: meetings/events, including "show my meetings today".
_RE_MEETING_LIST = re.compile(
    r"(?:"
    r"\blist\s+(?:(?:(?:of|the|all|my|this|upcoming|me|out|today(?:'s|s)?|tomorrow(?:'s|s)?)\s+)+|"
    r"(?:this\s+)?week(?:'s|s)?\s+)*(?:meetings|events|appointments)\b"
    r"|\bshow\s+(?:my|the)\s+(?:meetings|events|appointments)(?:\s+today)?\b"
    r")",
    re.I,
)
_RE_WHATS_ON_LIST_OBJECT = re.compile(
    r"\bwhat(?:'s|s| is)\s+on\s+"
    r"(?:(?:my|the|our|your|their|his|her|this|that|[\w-]+'s?)\s+)?"
    r"(?:lists?\b|to[\s-]?dos?\b|to[\s-]?do\s+list\b|"
    r"grocer(?:y|ies)(?:\s+list)?\b|shopping(?:\s+list)?\b|packing(?:\s+list)?\b)",
    re.I,
)
_RE_BARE_LIST_READ = re.compile(
    r"^\s*(?:my\s+)?(?:grocer(?:y|ies)|shopping\s+list|to[\s-]?do(?:\s+list)?|to[\s-]?dos)\s*[?.!]?\s*$",
    re.I,
)
# Only a list that is the thing asked "on" (not "work on the guest list").
_RE_ON_LIST = re.compile(
    r"\b(?:what(?:'s|s| is)|what\s+do\s+i\s+have|anything)\s+(?:(?:still|left|currently)\s+)?"
    r"on\s+(?:my|the|our|your|their|his|her|this|that|[\w-]+'s?)\s+"
    r"(?:(?!(?:for|about)\b)(?!to\b(?!-))[\w'-]+\s+){0,3}?list\b",
    re.I,
)
_NEGATED_LIST_MUTATION = re.compile(
    r"\b(?:don'?t|do\s+not|never|shouldn'?t|couldn'?t|cannot|can\s+not)\s+"
    r"(?:\w+\s+){0,4}?(?:clear|delete|empty|remove|add)\b",
    re.I,
)


def user_message_requests_meeting_list(text: str) -> bool:
    """True for "list the meetings" / "list today's events", not grocery lists."""
    return _RE_MEETING_LIST.search(text) is not None


def user_message_on_named_list(text: str) -> bool:
    """True when the sentence asks what is on a named list."""
    return _RE_ON_LIST.search(text) is not None


def user_message_whats_on_list_object(text: str) -> bool:
    """True when groceries/shopping/etc. are the object of "what's on"."""
    return _RE_WHATS_ON_LIST_OBJECT.search(text) is not None


def _list_message_clauses(text: str) -> list[str]:
    from hearth_nb.calendar_read import message_clauses

    return message_clauses(text)


def _clause_negates_list_write(clause: str, write_match: re.Match[str] | None) -> bool:
    if write_match is None:
        return False
    neg = _NEGATED_LIST_MUTATION.search(clause)
    if neg is None:
        return False
    return neg.start() <= write_match.start()


def _clause_has_affirmative_clear(clause: str) -> bool:
    low = clause.lower()
    m_clear = _RE_CLEAR.search(clause)
    if m_clear and not _clause_negates_list_write(clause, m_clear):
        return True
    if "delete" in low and "list" in low:
        m_del = re.search(r"\bdelete\b", clause, re.I)
        if m_del and not _clause_negates_list_write(clause, m_del):
            return True
    return False


def _clause_has_affirmative_add(clause: str) -> bool:
    m = _RE_ADD.search(clause)
    return m is not None and not _clause_negates_list_write(clause, m)


def _clause_has_affirmative_remove(clause: str) -> bool:
    m = _RE_REM.search(clause)
    return m is not None and not _clause_negates_list_write(clause, m)


def user_message_requests_list_read_only(text: str) -> bool:
    t = text.strip()
    if not t:
        return False
    if _RE_BARE_LIST_READ.match(t):
        return True
    if user_message_on_named_list(t) or _RE_READ.search(t) or _RE_TODO_LIST.search(t):
        return True
    return False


def user_message_requests_list_action(text: str) -> bool:
    from hearth_nb.turn_policy import user_message_requests_preference_list

    t = text.strip()
    if not t:
        return False
    if user_message_requests_preference_list(t):
        return False
    low = t.lower()
    if re.search(r"\blist\s+(?:my\s+)?(?:saved\s+)?preferences\b", low):
        return False
    if re.search(r"\blist\s+(?:my\s+)?skills\b", low):
        return False
    if "shortcut" in low:
        from hearth_nb.tools.shortcuts import (
            nb_shortcuts_enabled,
            user_message_requests_shortcut,
        )

        # Only a real list/run-shortcut request leaves list routing. With the
        # flag on or off, "add keyboard shortcuts to my todo list" stays a list.
        if nb_shortcuts_enabled() and user_message_requests_shortcut(t):
            return False
    clauses = _list_message_clauses(t)
    has_write = any(
        _clause_has_affirmative_add(c) or _clause_has_affirmative_remove(c) or _clause_has_affirmative_clear(c)
        for c in clauses
    )
    if user_message_requests_meeting_list(t) and not has_write:
        return False
    has_read = bool(
        _RE_READ.search(t)
        or _RE_TODO_LIST.search(t)
        or _RE_BARE_LIST_READ.match(t)
        or user_message_on_named_list(t)
        or re.search(r"\blist\b.+\bitems?\b", t, re.I)
    )
    if has_read and not has_write:
        from hearth_nb.calendar_read import user_message_whats_on_calendar

        if (
            "calendar" in low
            or "reminder" in low
            or re.search(r"\bwhat(?:'s| is)\s+on\s+(?:my\s+)?calendar", low)
            or user_message_whats_on_calendar(t)
        ):
            return False
    return has_write or has_read


def list_tool_allowlist(user_text: str) -> frozenset[str]:
    clauses = _list_message_clauses(user_text.strip())
    tools: set[str] = set()
    for clause in clauses:
        if _clause_has_affirmative_clear(clause):
            tools.update({"clear_list", "read_list"})
        if _clause_has_affirmative_remove(clause):
            tools.update({"remove_from_list", "read_list"})
        if _clause_has_affirmative_add(clause):
            tools.update({"add_to_list", "read_list"})
    if tools:
        return frozenset(tools)
    low = user_text.lower()
    if re.search(r"\bwhat(?:'s| is)\s+on\b", low) or _RE_READ.search(user_text):
        from hearth_nb.calendar_read import (
            nb_calendar_read_enabled,
            user_message_requests_calendar_read,
        )

        if nb_calendar_read_enabled() and user_message_requests_calendar_read(user_text):
            return frozenset()
        return frozenset({"read_list"})
    if _RE_TODO_LIST.search(user_text) or user_message_requests_list_read_only(user_text):
        return frozenset({"read_list"})
    if any(_NEGATED_LIST_MUTATION.search(c) for c in clauses) and not any(
        _clause_has_affirmative_clear(c) or _clause_has_affirmative_add(c) or _clause_has_affirmative_remove(c)
        for c in clauses
    ):
        return frozenset()
    return LIST_TOOL_NAMES

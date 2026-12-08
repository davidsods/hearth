"""SQLite named lists under ``$HEARTH_DATA_DIR/nb/lists.db`` (stdlib only)."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from hearth_nb.documents.sanitize import sanitize_document_text

HEARTH_NB_LISTS_ENABLED_ENV = "HEARTH_NB_LISTS_ENABLED"


def nb_lists_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_LISTS_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return True
    val = str(raw).strip().lower()
    if val in {"0", "false", "no", "off"}:
        return False
    return val in {"1", "true", "yes", "on"}


def _list_key(name: str) -> str:
    return name.strip().lower()


class SQLiteNamedListsStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._c = sqlite3.connect(path, check_same_thread=False)
        self._c.row_factory = sqlite3.Row
        with self._lock:
            self._c.execute(
                "CREATE TABLE IF NOT EXISTS list_items ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " chat_id TEXT NOT NULL,"
                " list_key TEXT NOT NULL,"
                " list_label TEXT NOT NULL,"
                " item_text TEXT NOT NULL,"
                " created_at TEXT NOT NULL)"
            )
            self._c.execute(
                "CREATE INDEX IF NOT EXISTS idx_list_items_chat_key "
                "ON list_items (chat_id, list_key)"
            )
            self._c.commit()

    def close(self) -> None:
        self._c.close()

    def add_items(self, *, chat_id: str, list_name: str, items: list[str]) -> tuple[int, str]:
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
            self._c.commit()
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

    def items_for_list(self, *, chat_id: str, list_name: str) -> tuple[list[str], str]:
        key = _list_key(list_name)
        with self._lock:
            rows = self._c.execute(
                "SELECT item_text, list_label FROM list_items WHERE chat_id=? AND list_key=? "
                "ORDER BY id",
                (str(chat_id), key),
            ).fetchall()
        if not rows:
            return [], list_name.strip() or key
        label = str(rows[0]["list_label"])
        return [str(r["item_text"]) for r in rows], label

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
    root = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser() / "nb"
    root.mkdir(parents=True, exist_ok=True)
    return root / "lists.db"


def get_lists_store() -> SQLiteNamedListsStore:
    global _STORE
    if _STORE is None:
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
# Calendar reads: "list the meetings", "list of today's meetings", "list my meetings".
_RE_MEETING_LIST = re.compile(
    r"\blist\s+(?:(?:of|the|all|my|today(?:'s|s)?|tomorrow(?:'s|s)?)\s+)*"
    r"(?:meetings|events|appointments)\b",
    re.I,
)
# Only a list that is the thing asked "on" (not "work on the guest list").
_RE_ON_LIST = re.compile(
    r"\b(?:what(?:'s|s| is)|what\s+do\s+i\s+have|anything)\s+(?:(?:still|left|currently)\s+)?"
    r"on\s+(?:my|the|our|your|their|his|her|this|that|[\w-]+'s?)\s+"
    r"(?:(?!(?:for|about)\b)(?!to\b(?!-))[\w'-]+\s+){0,3}?list\b",
    re.I,
)
# "don't delete that from the list" is not a clear.
_NEGATED_LIST_MUTATION = re.compile(
    r"\b(?:don'?t|do\s+not|never)\s+(?:\w+\s+){0,4}?(?:clear|delete|empty|remove)\b",
    re.I,
)


def user_message_requests_meeting_list(text: str) -> bool:
    """True for "list the meetings" / "list today's events", not grocery lists."""
    return _RE_MEETING_LIST.search(text) is not None


def user_message_on_named_list(text: str) -> bool:
    """True when the sentence asks what is on a named list."""
    return _RE_ON_LIST.search(text) is not None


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
    negated = _NEGATED_LIST_MUTATION.search(t) is not None
    has_write = bool(
        _RE_ADD.search(t)
        or (not negated and _RE_REM.search(t))
        or (not negated and _RE_CLEAR.search(t))
    )
    if user_message_requests_meeting_list(t) and not has_write:
        return False
    has_read = bool(
        _RE_READ.search(t)
        or _RE_TODO_LIST.search(t)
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
    low = user_text.lower()
    negated = _NEGATED_LIST_MUTATION.search(user_text) is not None
    if not negated and (_RE_CLEAR.search(user_text) or ("delete" in low and "list" in low)):
        return frozenset({"clear_list", "read_list"})
    if _RE_READ.search(user_text) or re.search(r"\bwhat(?:'s| is)\s+on\b", low):
        return frozenset({"read_list"})
    if not negated and _RE_REM.search(user_text):
        return frozenset({"remove_from_list", "read_list"})
    if _RE_ADD.search(user_text):
        return frozenset({"add_to_list", "read_list"})
    if _RE_TODO_LIST.search(user_text):
        return frozenset({"read_list"})
    if negated:
        return frozenset()
    return LIST_TOOL_NAMES
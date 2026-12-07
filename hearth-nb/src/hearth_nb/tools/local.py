"""Preference and local-file tools advertised on the same turns as the old daemon."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.documents.sanitize import MAX_PREFERENCE_VALUE_LEN
from hearth_nb.preference_turn import (
    list_preferences_tool_result,
    preference_turn_enabled,
    save_preference_tool_result,
)
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.turn_policy import user_message_requests_preference_save

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}


def _user_text() -> str:
    ctx = get_reminder_turn_context()
    return ctx.user_turn_text if ctx is not None else ""


def _preference_validation_corpus() -> str:
    ctx = get_reminder_turn_context()
    if ctx is None:
        return ""
    parts = [ctx.user_turn_text or ""]
    if ctx.untrusted_document_text and user_message_requests_preference_save(
        ctx.user_turn_text or ""
    ):
        parts.append(ctx.untrusted_document_text)
    return "\n".join(parts)


def _db_path() -> Path:
    root = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser() / "nb"
    root.mkdir(parents=True, exist_ok=True)
    return root / "preferences.db"


def _conn() -> sqlite3.Connection:
    path = str(_db_path())
    with _LOCK:
        conn = _CONNS.get(path)
        if conn is None:
            conn = sqlite3.connect(path, check_same_thread=False)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS preferences ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL, source TEXT NOT NULL)"
            )
            conn.commit()
            _CONNS[path] = conn
        return conn


def _clean_key(key: str) -> str:
    return key.strip().lower().replace(" ", "_")


def _hearth_db_store():
    from hearth_nb.app import load_settings
    from hearth_nb.document_memory import hearth_db_store

    return hearth_db_store(load_settings().data_dir)


def _verify_preference_row(key: str, value: str) -> bool:
    cleaned = _clean_key(key)
    with _LOCK:
        row = _conn().execute(
            "SELECT value FROM preferences WHERE key = ?", (cleaned,)
        ).fetchone()
    return row is not None and str(row[0]) == value.strip()


class SavePreferenceTool(Tool):
    @property
    def name(self) -> str:
        return "save_preference"

    @property
    def description(self) -> str:
        return "Save a durable user preference that should survive restarts."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
            },
            "required": ["key", "value"],
        }

    async def execute(self, key: str = "", value: str = "", **_: Any) -> ToolResult:
        if preference_turn_enabled():
            from hearth_nb.preference_turn import active_preference_memory

            mem = active_preference_memory() or _hearth_db_store()
            ctx = get_reminder_turn_context()
            ut = (ctx.user_turn_text if ctx else "") or ""
            doc_excerpt = ctx.untrusted_document_text if ctx else None
            body = save_preference_tool_result(
                mem,
                key=key,
                value=value,
                source="agent",
                user_turn_text=ut or None,
                untrusted_document_text=doc_excerpt,
            )
            return ToolResult(body)

        cleaned = _clean_key(key)
        stored = value.strip()
        if not cleaned:
            return ToolResult("TOOL_ERROR: preference key must not be empty.")
        if not stored:
            return ToolResult("TOOL_ERROR: preference value must not be empty.")
        if len(stored) > MAX_PREFERENCE_VALUE_LEN:
            return ToolResult(
                f"TOOL_ERROR: preference value must be at most {MAX_PREFERENCE_VALUE_LEN} characters."
            )
        ctx = get_reminder_turn_context()
        ut = (ctx.user_turn_text if ctx else "") or ""
        has_doc = bool(
            ctx
            and ctx.untrusted_document_text
            and user_message_requests_preference_save(ut)
        )
        if has_doc:
            hay_us = ut.lower().replace(" ", "_")
            label = cleaned.replace("_", " ")
            if cleaned not in hay_us and label not in ut.lower():
                return ToolResult(
                    "TOOL_ERROR: preference key must match what the user asked to remember."
                )
        user = _preference_validation_corpus()
        if user and stored.lower() not in user.lower():
            return ToolResult(
                "TOOL_ERROR: preference value must appear in the user's message."
            )
        with _LOCK:
            _conn().execute(
                "INSERT INTO preferences (key, value, source) VALUES (?, ?, 'agent') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, source=excluded.source",
                (cleaned, stored),
            )
            _conn().commit()
        if not _verify_preference_row(cleaned, stored):
            return ToolResult(
                "TOOL_ERROR: preference was not persisted to the store. "
                "Do not claim the preference was saved."
            )
        return ToolResult(f"Saved preference {cleaned}={stored}")


class ListPreferencesTool(Tool):
    @property
    def name(self) -> str:
        return "list_preferences"

    @property
    def description(self) -> str:
        return "List durable preferences stored for this user."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_: Any) -> ToolResult:
        if preference_turn_enabled():
            from hearth_nb.preference_turn import active_preference_memory

            mem = active_preference_memory() or _hearth_db_store()
            return ToolResult(list_preferences_tool_result(mem))

        with _LOCK:
            rows = _conn().execute(
                "SELECT key, value FROM preferences ORDER BY key"
            ).fetchall()
        if not rows:
            return ToolResult("No preferences stored yet.")
        return ToolResult("\n".join(f"{key}: {value}" for key, value in rows))


class SearchLocalFilesTool(Tool):
    @property
    def name(self) -> str:
        return "search_local_files"

    @property
    def description(self) -> str:
        return "Search local files by name under the Hearth data directory."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        }

    async def execute(self, query: str = "", limit: int = 25, **_: Any) -> ToolResult:
        needle = query.strip().lower()
        if not needle:
            return ToolResult("TOOL_ERROR: file search query must not be empty.")
        cap = max(1, min(int(limit or 25), 100))
        roots = [Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()]
        extra = os.environ.get("HEARTH_FILE_SEARCH_ROOTS", "")
        roots.extend(Path(part).expanduser() for part in extra.split(",") if part.strip())
        hits: list[str] = []
        scanned = 0
        for root in roots:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [name for name in dirnames if not name.startswith(".")][:40]
                for name in filenames:
                    scanned += 1
                    if needle in name.lower():
                        hits.append(str(Path(dirpath) / name))
                        if len(hits) >= cap:
                            return ToolResult("\n".join(hits))
                    if scanned >= 2000:
                        break
                if scanned >= 2000:
                    break
        if not hits:
            return ToolResult(
                "No matching files found (or search timed out). Do not claim files were found."
            )
        return ToolResult("\n".join(hits))


def local_tools() -> list[Tool]:
    return [SavePreferenceTool(), ListPreferencesTool(), SearchLocalFilesTool()]

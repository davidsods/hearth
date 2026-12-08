"""Preference and local-file tools advertised on the same turns as the old daemon."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.preference_turn import (
    coerce_preference_tool_args,
    list_preferences_tool_result,
    preference_turn_enabled,
    save_preference_tool_result,
)
from hearth_nb.reminders.runtime import get_reminder_turn_context

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}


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


def _mirror_roundtrip_preferences_db(*, key: str, value: str, source: str) -> None:
    """Telegram roundtrip harness reads ``nb/preferences.db`` when the turn flag is off."""
    cleaned = _clean_key(key)
    if not cleaned:
        return
    stored = value.strip()
    if not stored:
        return
    with _LOCK:
        _conn().execute(
            "INSERT INTO preferences (key, value, source) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, source=excluded.source",
            (cleaned, stored, source),
        )
        _conn().commit()


def _hearth_db_store():
    from hearth_nb.document_memory import hearth_db_store

    data_dir = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return hearth_db_store(data_dir)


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
                "preference_key": {"type": "string"},
                "preference_value": {"type": "string"},
            },
        }

    async def execute(self, key: str = "", value: str = "", **extra: Any) -> ToolResult:
        ctx = get_reminder_turn_context()
        ut = (ctx.user_turn_text if ctx else "") or ""
        key, value = coerce_preference_tool_args(
            key, value, extra, user_turn_text=ut or None
        )
        mem = _hearth_db_store()
        doc_excerpt = ctx.untrusted_document_text if ctx else None
        body = save_preference_tool_result(
            mem,
            key=key,
            value=value,
            source="agent",
            user_turn_text=ut or None,
            untrusted_document_text=doc_excerpt,
        )
        if (
            not preference_turn_enabled()
            and body.startswith("Saved preference ")
        ):
            cleaned_key = _clean_key(key)
            stored_val = value.strip()
            _mirror_roundtrip_preferences_db(key=cleaned_key, value=stored_val, source="agent")
        return ToolResult(body)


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

"""Bounded, local replay of completed Hearth turns using nanobot's session store."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from nanobot.session.manager import Session
from nanobot.session.sqlite_store import SqliteSessionStore

from hearth_nb.secret_redaction import redact_secrets

THREAD_HISTORY_FLAG = "HEARTH_NB_THREAD_HISTORY_ENABLED"
MAX_TURNS = 8
MAX_CHARS = 8192


def thread_history_enabled() -> bool:
    return os.getenv(THREAD_HISTORY_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def _recent_turns(messages: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    """Keep a contiguous suffix of whole user/assistant pairs within both limits."""
    start = len(messages)
    oldest = max(0, len(messages) - 2 * MAX_TURNS)
    for index in range(len(messages) - 2, oldest - 1, -2):
        user, assistant = messages[index : index + 2]
        if user.get("role") != "user" or assistant.get("role") != "assistant":
            break
        user_text, reply = user.get("content"), assistant.get("content")
        if not isinstance(user_text, str) or not isinstance(reply, str):
            break
        max_chars -= len(user_text) + len(reply)
        if max_chars < 0:
            break
        start = index
    return messages[start:]


class ThreadHistory:
    def __init__(self, workspace: Path, chat_id: str, num_ctx: int) -> None:
        directory = workspace / "thread-history"
        if directory.is_symlink() or directory.resolve().is_relative_to((Path.home() / ".nanobot").resolve()):
            raise ValueError("Thread history must use the nb data directory outside ~/.nanobot")
        directory.mkdir(mode=0o700, exist_ok=True)
        self._store = SqliteSessionStore(directory)
        # Initialize against a dedicated directory so legacy nanobot sessions are never imported.
        self._store.initialize(directory)
        self._key = f"hearth-nb:{chat_id}"
        # Hearth estimates four characters per token. Reserve at most a quarter of num_ctx.
        self._max_chars = min(MAX_CHARS, num_ctx)

    def messages(self, available_chars: int) -> list[dict[str, str]]:
        session = self._store.load(self._key)
        if session is None:
            return []
        return [
            {"role": message["role"], "content": message["content"]}
            for message in _recent_turns(session.messages, min(self._max_chars, available_chars))
        ]

    def append(self, user_text: str, reply: str) -> None:
        user_text = redact_secrets(user_text)
        reply = redact_secrets(reply)
        # Leave room for both sides of the newest turn even if either message is huge.
        user_limit = self._max_chars - min(len(reply), self._max_chars // 2)
        user_text = user_text[:user_limit]
        reply = reply[: self._max_chars - len(user_text)]
        with self._store.transaction():
            session = self._store.load(self._key) or Session(key=self._key)
            session.add_message("user", user_text)
            session.add_message("assistant", reply)
            session.messages = _recent_turns(session.messages, self._max_chars)
            self._store.save(session)

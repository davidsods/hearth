"""Bounded, local replay of completed Hearth turns using nanobot's session store.

Tool-output-derived text is stored marked untrusted and replayed inside the
same untrusted-page fence ``web_content_sanitize`` uses for tool output.
It is never replayed as assistant speech. Ordinary replies stay assistant
text. Sessions stay scoped to ``hearth-nb:{chat_id}``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from nanobot.session.manager import Session
from nanobot.session.sqlite_store import SqliteSessionStore

from hearth_nb.secret_redaction import redact_secrets

THREAD_HISTORY_FLAG = "HEARTH_NB_THREAD_HISTORY_ENABLED"
MAX_TURNS = 8
MAX_CHARS = 8192

# Stored assistant prefix. Replay strips it and does not emit role=assistant.
_MARK = "HEARTH_NB_UNTRUSTED_TOOL_OUTPUT"
_SPLIT = "HEARTH_NB_REPLAY_ASSISTANT"
_REPLAY_LABEL = "replayed-tool-output"

_TOOL_NARRATION = re.compile(
    r"\b(?:research_web_page|search_web)\b[^\n]{0,60}\breturned\b",
    re.IGNORECASE,
)


def thread_history_enabled() -> bool:
    return os.getenv(THREAD_HISTORY_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def _normalized_lines(text: str) -> str:
    return "\n".join(line.strip() for line in (text or "").splitlines() if line.strip())


def _is_tool_output_derived(text: str) -> bool:
    """True when assistant text is tool output (or the sanitizer would change it)."""
    raw = (text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if "hearth_untrusted_page_" in low or low.startswith("content from "):
        return True
    if "tool_error:" in low:
        return True
    if _TOOL_NARRATION.search(raw):
        return True
    from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload

    plain = page_plaintext_from_tool_payload(raw)
    return _normalized_lines(plain) != _normalized_lines(raw)


def fence_untrusted_tool_output(text: str) -> str:
    """Sanitize and wrap with the existing untrusted-page fence. Does not loosen it."""
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    return adopt_research_page_for_tool(_REPLAY_LABEL, text)


def _reply_contains_tool_payload(reply: str, tool_outputs: Sequence[str]) -> bool:
    cleaned = reply.strip()
    if not cleaned:
        return False
    for raw in tool_outputs:
        text = redact_secrets(raw).strip()
        if text and (cleaned == text or (len(text) >= 24 and text in cleaned)):
            return True
    return False


def encode_untrusted_assistant(reply: str, tool_outputs: Sequence[str] = ()) -> str | None:
    """Marked stored text, or None when ``reply`` is ordinary assistant speech."""
    blobs: list[str] = []
    seen: set[str] = set()
    candidates = [redact_secrets(raw).strip() for raw in tool_outputs]
    if _is_tool_output_derived(reply):
        candidates.append(reply.strip())
    for text in candidates:
        if text and text not in seen:
            seen.add(text)
            blobs.append(text)
    if not blobs:
        return None
    fenced = "\n\n".join(fence_untrusted_tool_output(blob) for blob in blobs)
    safe = ""
    cleaned = reply.strip()
    if (
        cleaned
        and not _is_tool_output_derived(cleaned)
        and not _reply_contains_tool_payload(cleaned, tool_outputs)
    ):
        safe = cleaned
    if safe:
        return f"{_MARK}\n{fenced}\n{_SPLIT}\n{safe}"
    return f"{_MARK}\n{fenced}"


def replay_stored_assistant(content: str) -> list[dict[str, str]]:
    """Turn one stored assistant string into model messages.

    Marked tool output is fenced untrusted data with role user. Raw tool
    output is never returned as assistant text.
    """
    if content.startswith(_MARK + "\n"):
        rest = content[len(_MARK) + 1 :]
        fenced, sep, safe = rest.partition(f"\n{_SPLIT}\n")
        out: list[dict[str, str]] = []
        if fenced.strip():
            out.append({"role": "user", "content": fenced})
        if sep and safe.strip():
            out.append({"role": "assistant", "content": safe})
        return out
    if _is_tool_output_derived(content):
        fenced = fence_untrusted_tool_output(content)
        if not fenced.strip():
            return []
        return [{"role": "user", "content": fenced}]
    return [{"role": "assistant", "content": content}]


def replay_text_messages(pairs: Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    """Replay prior user/assistant rows. Drop other roles. Fence tool output."""
    out: list[dict[str, str]] = []
    for role, content in pairs:
        text = str(content or "")
        if not text:
            continue
        if role == "user":
            out.append({"role": "user", "content": text})
        elif role == "assistant":
            out.extend(replay_stored_assistant(text))
    return out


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
        replayed: list[dict[str, str]] = []
        for message in _recent_turns(session.messages, min(self._max_chars, available_chars)):
            role = message.get("role")
            content = message.get("content")
            if not isinstance(content, str) or not content:
                continue
            if role == "user":
                replayed.append({"role": "user", "content": content})
            elif role == "assistant":
                replayed.extend(replay_stored_assistant(content))
        return replayed

    def append(
        self,
        user_text: str,
        reply: str,
        *,
        tool_outputs: Sequence[str] | None = None,
    ) -> None:
        user_text = redact_secrets(user_text)
        reply = redact_secrets(reply)
        stored_reply = encode_untrusted_assistant(reply, tool_outputs or ()) or reply
        # Leave room for both sides of the newest turn even if either message is huge.
        user_limit = self._max_chars - min(len(stored_reply), self._max_chars // 2)
        user_text = user_text[:user_limit]
        stored_reply = stored_reply[: self._max_chars - len(user_text)]
        with self._store.transaction():
            session = self._store.load(self._key) or Session(key=self._key)
            session.add_message("user", user_text)
            session.add_message("assistant", stored_reply)
            session.messages = _recent_turns(session.messages, self._max_chars)
            self._store.save(session)

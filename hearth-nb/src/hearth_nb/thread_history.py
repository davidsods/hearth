"""Bounded, local replay of completed Hearth turns using nanobot's session store.

Tool output is stored as structured fields (role, untrusted flag, content),
never as in-band marker strings. Replay fences that content with the existing
page sanitizer and emits it as user data, not assistant speech. Ordinary
replies stay assistant text. Sessions stay scoped to ``hearth-nb:{chat_id}``.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from nanobot.session.manager import Session
from nanobot.session.sqlite_store import SqliteSessionStore

from hearth_nb.secret_redaction import redact_secrets

THREAD_HISTORY_FLAG = "HEARTH_NB_THREAD_HISTORY_ENABLED"
MAX_TURNS = 8
MAX_CHARS = 8192
_UNTRUSTED = "untrusted"
_REPLAY_LABEL = "replayed-tool-output"

_TOOL_NARRATION = re.compile(
    r"\b(?:research_web_page|search_web)\b[^\n]{0,60}\breturned\b",
    re.IGNORECASE,
)
_PAGE_START = re.compile(r"HEARTH_UNTRUSTED_PAGE_START:([0-9a-fA-F]+)")
_PAGE_END = re.compile(r"HEARTH_UNTRUSTED_PAGE_END:([0-9a-fA-F]+)")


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


def _plain_tool_text(text: str) -> str:
    """Page text with any existing fence removed, so truncation cannot slice a wrapper."""
    from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload

    plain = page_plaintext_from_tool_payload(text).strip()
    return plain or (text or "").strip()


def fence_untrusted_tool_output(text: str) -> str:
    """Sanitize and wrap with the existing untrusted-page fence. Does not loosen it."""
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    return adopt_research_page_for_tool(_REPLAY_LABEL, text)


def fence_is_closed(text: str) -> bool:
    """A wrapped page has one matching start and end. Tool errors have neither."""
    starts = _PAGE_START.findall(text or "")
    ends = _PAGE_END.findall(text or "")
    if not starts and not ends:
        return True
    return len(starts) == 1 and starts == ends and text.find(starts[0]) < text.rfind(ends[0])


def _fence_truncated(payload: str, budget: int) -> str:
    """Truncate plaintext first, then fence, so the stored fence is always closed."""
    payload = _plain_tool_text(payload)
    if not payload or budget <= 0:
        return ""
    overhead = len(fence_untrusted_tool_output("x")) - 1
    room = budget - overhead
    if room < 1:
        return ""
    chunk = payload[:room]
    fenced = fence_untrusted_tool_output(chunk)
    while fenced and len(fenced) > budget and chunk:
        overflow = len(fenced) - budget
        chunk = chunk[: max(0, len(chunk) - overflow)]
        fenced = fence_untrusted_tool_output(chunk) if chunk.strip() else ""
    if not fenced or not fence_is_closed(fenced):
        return ""
    return fenced


def _untrusted_payload(reply: str, tool_outputs: Sequence[str]) -> str | None:
    """Raw text to fence, or None when the turn did not use untrusted output.

    Any reply from a turn that produced tool output is untrusted, including a
    partial quote. A reply that is itself tool output is untrusted too.
    """
    outputs = [_plain_tool_text(redact_secrets(raw)) for raw in tool_outputs]
    outputs = [text for text in outputs if text]
    cleaned = _plain_tool_text(redact_secrets(reply))
    if outputs:
        parts: list[str] = []
        seen: set[str] = set()
        for text in [*outputs, cleaned]:
            if text and text not in seen:
                seen.add(text)
                parts.append(text)
        return "\n\n".join(parts)
    if cleaned and _is_tool_output_derived(cleaned):
        return cleaned
    return None


def replay_stored_assistant(message: dict[str, Any] | str) -> list[dict[str, str]]:
    """Turn one stored assistant record into model messages.

    Untrusted records are already fenced and are returned as user data.
    Raw tool output is never returned as assistant text.
    """
    if isinstance(message, str):
        content = message
        untrusted = False
    else:
        content = str(message.get("content") or "")
        untrusted = message.get(_UNTRUSTED) is True
    if not content:
        return []
    if untrusted:
        if not fence_is_closed(content):
            return []
        return [{"role": "user", "content": content}]
    if _is_tool_output_derived(content):
        fenced = fence_untrusted_tool_output(content)
        if not fenced.strip() or not fence_is_closed(fenced):
            return []
        return [{"role": "user", "content": fenced}]
    return [{"role": "assistant", "content": content}]


def replay_text_messages(pairs: Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    """Replay prior user/assistant/system rows. Drop other roles. Fence tool output."""
    out: list[dict[str, str]] = []
    for role, content in pairs:
        text = str(content or "")
        if not text:
            continue
        if role == "user":
            out.append({"role": "user", "content": text})
        elif role == "system":
            out.append({"role": "system", "content": text})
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


def _history_dir(workspace: Path) -> Path:
    directory = workspace / "thread-history"
    if directory.is_symlink() or directory.resolve().is_relative_to((Path.home() / ".nanobot").resolve()):
        raise ValueError("Thread history must use the nb data directory outside ~/.nanobot")
    return directory


def wipe_thread_history(workspace: Path) -> None:
    """Delete every chat's thread history under ``workspace``."""
    directory = _history_dir(workspace)
    if directory.exists():
        shutil.rmtree(directory)


class ThreadHistory:
    def __init__(self, workspace: Path, chat_id: str, num_ctx: int) -> None:
        directory = _history_dir(workspace)
        directory.mkdir(mode=0o700, exist_ok=True)
        self._workspace = workspace
        self._store = SqliteSessionStore(directory)
        # Initialize against a dedicated directory so legacy nanobot sessions are never imported.
        self._store.initialize(directory)
        self._key = f"hearth-nb:{chat_id}"
        # Hearth estimates four characters per token. Reserve at most a quarter of num_ctx.
        self._max_chars = min(MAX_CHARS, max(0, num_ctx))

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
                replayed.extend(replay_stored_assistant(message))
        return replayed

    def forget(self) -> None:
        """Delete this chat's stored turns. Other chats in the directory stay."""
        self._store.delete(self._key)

    def append(
        self,
        user_text: str,
        reply: str,
        *,
        tool_outputs: Sequence[str] | None = None,
    ) -> None:
        user_text = redact_secrets(user_text)
        reply = redact_secrets(reply)
        payload = _untrusted_payload(reply, tool_outputs or ())
        if payload is None:
            user_text, stored = _fit_plain(user_text, reply, self._max_chars)
            untrusted = False
        else:
            user_text, stored = _fit_untrusted(user_text, payload, self._max_chars)
            untrusted = True
        if not user_text and not stored:
            return
        with self._store.transaction():
            session = self._store.load(self._key) or Session(key=self._key)
            if user_text:
                session.add_message("user", user_text, **{_UNTRUSTED: False})
            if stored:
                session.add_message("assistant", stored, **{_UNTRUSTED: untrusted})
            session.messages = _recent_turns(session.messages, self._max_chars)
            self._store.save(session)


def _fit_plain(user_text: str, reply: str, max_chars: int) -> tuple[str, str]:
    if max_chars < 1:
        return "", ""
    user_text = user_text[: max_chars - min(len(reply), max_chars // 2)]
    reply = reply[: max_chars - len(user_text)]
    return user_text, reply


def _fit_untrusted(user_text: str, payload: str, max_chars: int) -> tuple[str, str]:
    """Keep a closed fence inside ``max_chars`` by shortening the page, not the wrapper."""
    if max_chars < 1:
        return "", ""
    overhead = len(fence_untrusted_tool_output("x")) - 1
    if max_chars <= overhead:
        return user_text[:max_chars], ""
    user_cap = min(len(user_text), max_chars - overhead - 1)
    half = max_chars // 2
    if half < user_cap and max_chars - half > overhead:
        user_cap = half
    user_text = user_text[: max(0, user_cap)]
    return user_text, _fence_truncated(payload, max_chars - len(user_text))

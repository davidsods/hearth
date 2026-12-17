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

from hearth_nb.store.db import get_hearth_db, lookup_hearth_handle, resolve_hearth_db_path
from hearth_nb.store.session_store import HearthThreadSessionStore

from hearth_nb.flags import flag_env_value
from hearth_nb.secret_redaction import redact_secrets

HISTORY_FLAG = "HEARTH_NB_HISTORY_ENABLED"
LEGACY_THREAD_HISTORY_FLAG = "HEARTH_NB_THREAD_HISTORY_ENABLED"
# Kept for callers that still import the old name.
THREAD_HISTORY_FLAG = HISTORY_FLAG

_DEFAULT_MAX_TURNS = 8
_DEFAULT_MAX_CHARS = 8192
_UNTRUSTED = "untrusted"
_REPLAY_LABEL = "replayed-tool-output"
_FILTERED_NOTE = "[content filtered]"

_TOOL_NARRATION = re.compile(
    r"\b(?:research_web_page|search_web)\b[^\n]{0,60}\breturned\b",
    re.IGNORECASE,
)
# Whole lines only. The sanitizer drops the same shape; an inline mention must not count.
_PAGE_START_LINE = re.compile(r"HEARTH_UNTRUSTED_PAGE_START:([0-9a-fA-F]+)\Z")
_PAGE_END_LINE = re.compile(r"HEARTH_UNTRUSTED_PAGE_END:([0-9a-fA-F]+)\Z")


def thread_history_enabled() -> bool:
    return flag_env_value(HISTORY_FLAG) or flag_env_value(LEGACY_THREAD_HISTORY_FLAG)


def _history_max_turns() -> int:
    raw = os.getenv("HEARTH_NB_HISTORY_MAX_TURNS", "").strip()
    if not raw:
        return _DEFAULT_MAX_TURNS
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_MAX_TURNS
    return max(0, value)


def _history_max_chars(num_ctx: int) -> int:
    raw = os.getenv("HEARTH_NB_HISTORY_MAX_CHARS", "").strip()
    cap = _DEFAULT_MAX_CHARS
    if raw:
        try:
            cap = max(0, int(raw))
        except ValueError:
            cap = _DEFAULT_MAX_CHARS
    return min(cap, max(0, num_ctx))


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
    """Page text with any existing fence removed, so truncation cannot slice a wrapper.

    When the sanitizer removes everything, return a fixed note. Falling back to the
    raw text would let a later length cut drop the trigger and store the rest.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload

    plain = page_plaintext_from_tool_payload(raw).strip()
    return plain or _FILTERED_NOTE


def fence_untrusted_tool_output(text: str) -> str:
    """Sanitize and wrap with the existing untrusted-page fence. Does not loosen it."""
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    return adopt_research_page_for_tool(_REPLAY_LABEL, text)


def fence_is_closed(text: str) -> bool:
    """A wrapped page has one matching whole-line start and end. Tool errors have neither."""
    starts: list[str] = []
    ends: list[str] = []
    start_at = -1
    end_at = -1
    for index, line in enumerate((text or "").splitlines()):
        stripped = line.strip()
        start = _PAGE_START_LINE.fullmatch(stripped)
        end = _PAGE_END_LINE.fullmatch(stripped)
        if start:
            starts.append(start.group(1))
            start_at = index
        elif end:
            ends.append(end.group(1))
            end_at = index
    if not starts and not ends:
        return True
    return len(starts) == 1 and starts == ends and start_at < end_at


def _fence_tool_and_reply(tool: str, reply: str, budget: int) -> str:
    """Fence tool text and the reply. The reply is reserved; only the tool text is trimmed."""
    tool = _plain_tool_text(tool)
    reply = _plain_tool_text(reply)
    if budget <= 0 or (not tool and not reply):
        return ""
    overhead = len(fence_untrusted_tool_output("x")) - 1
    room = budget - overhead
    if room < 1:
        return ""
    reply_keep = reply[:room]
    tool_room = room - len(reply_keep) - (2 if tool and reply_keep else 0)
    tool_keep = tool[: max(0, tool_room)]

    def _chunk() -> str:
        if tool_keep and reply_keep:
            return f"{tool_keep}\n\n{reply_keep}"
        return tool_keep or reply_keep

    chunk = _chunk().strip()
    fenced = fence_untrusted_tool_output(chunk) if chunk else ""
    while fenced and len(fenced) > budget and tool_keep:
        overflow = max(1, len(fenced) - budget)
        tool_keep = tool_keep[: max(0, len(tool_keep) - overflow)].rstrip()
        chunk = _chunk().strip()
        fenced = fence_untrusted_tool_output(chunk) if chunk else ""
    while fenced and len(fenced) > budget and reply_keep:
        overflow = max(1, len(fenced) - budget)
        reply_keep = reply_keep[: max(0, len(reply_keep) - overflow)].rstrip()
        chunk = _chunk().strip()
        fenced = fence_untrusted_tool_output(chunk) if chunk else ""
    if not fenced or not fence_is_closed(fenced):
        return ""
    return fenced


def _untrusted_parts(reply: str, tool_outputs: Sequence[str]) -> tuple[str, str] | None:
    """Tool text and reply to fence, or None when the turn did not use untrusted output.

    Any reply from a turn that produced tool output is untrusted, including a
    partial quote. A reply that is itself tool output is untrusted too.
    """
    outputs = [redact_secrets(raw).strip() for raw in tool_outputs]
    outputs = [text for text in outputs if text]
    cleaned = redact_secrets(reply).strip()
    if outputs:
        reply_part = "" if cleaned in outputs else cleaned
        return "\n\n".join(outputs), reply_part
    if cleaned and _is_tool_output_derived(cleaned):
        return "", cleaned
    return None


def replay_stored_assistant(
    message: dict[str, Any] | str,
    *,
    system_prompt: str | None = None,
) -> list[dict[str, str]]:
    """Turn one stored assistant record into model messages.

    Untrusted records are already fenced and are returned as user data.
    Raw tool output is never returned as assistant text.
    """
    from hearth_nb.reply_prompt_guard import reply_looks_like_system_prompt_leak

    if isinstance(message, str):
        content = message
        untrusted = False
    else:
        content = str(message.get("content") or "")
        untrusted = message.get(_UNTRUSTED) is True
    if not content:
        return []
    if reply_looks_like_system_prompt_leak(content, system_prompt=system_prompt):
        return []
    if untrusted:
        if not fence_is_closed(content):
            return []
        from hearth_nb.photos.prompt import collapse_prior_photo_blocks_in_replay

        content = collapse_prior_photo_blocks_in_replay(content)
        return [{"role": "user", "content": content}]
    if _is_tool_output_derived(content):
        fenced = fence_untrusted_tool_output(content)
        if not fenced.strip() or not fence_is_closed(fenced):
            return []
        return [{"role": "user", "content": fenced}]
    return [{"role": "assistant", "content": content}]


def replay_text_messages(
    pairs: Iterable[tuple[str, str]],
    *,
    system_prompt: str | None = None,
) -> list[dict[str, str]]:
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
            out.extend(replay_stored_assistant(text, system_prompt=system_prompt))
    return out


def _recent_turns(messages: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    """Keep a contiguous suffix of whole user/assistant pairs within both limits."""
    start = len(messages)
    oldest = max(0, len(messages) - 2 * _history_max_turns())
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
    data_dir = workspace.parent if workspace.name == "nb" else workspace
    db_path = resolve_hearth_db_path(data_dir)
    handle = lookup_hearth_handle(db_path)
    if handle is None and db_path.is_file():
        handle = get_hearth_db(data_dir)
    if handle is None:
        return
    with handle.lock:
        if handle.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
        ).fetchone():
            handle.conn.execute("DELETE FROM sessions WHERE key LIKE 'hearth-nb:%'")
            handle.conn.commit()


class ThreadHistory:
    def __init__(self, workspace: Path, chat_id: str, num_ctx: int) -> None:
        directory = _history_dir(workspace)
        directory.mkdir(mode=0o700, exist_ok=True)
        self._workspace = workspace
        data_dir = workspace.parent if workspace.name == "nb" else workspace
        get_hearth_db(data_dir)
        db_path = resolve_hearth_db_path(data_dir)
        self._store = HearthThreadSessionStore(db_path)
        # Initialize against a dedicated directory so legacy nanobot sessions are never imported.
        self._store.initialize(directory)
        self._key = f"hearth-nb:{chat_id}"
        self._max_chars = _history_max_chars(num_ctx)

    def messages(
        self,
        available_chars: int,
        *,
        system_prompt: str | None = None,
    ) -> list[dict[str, str]]:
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
                from hearth_nb.photos.prompt import collapse_prior_photo_blocks_in_replay

                replayed.append(
                    {
                        "role": "user",
                        "content": collapse_prior_photo_blocks_in_replay(content),
                    }
                )
            elif role == "assistant":
                replayed.extend(
                    replay_stored_assistant(message, system_prompt=system_prompt)
                )
        return replayed

    def replay_contains_untrusted(self, available_chars: int) -> bool:
        """True when the same window ``messages`` would replay includes an untrusted record."""
        session = self._store.load(self._key)
        if session is None:
            return False
        window = _recent_turns(session.messages, min(self._max_chars, max(0, available_chars)))
        for message in window:
            if message.get(_UNTRUSTED) is not True:
                continue
            content = message.get("content")
            if isinstance(content, str) and content.strip() and fence_is_closed(content):
                return True
        return False

    def forget(self) -> None:
        """Delete this chat's stored turns. Other chats in the directory stay."""
        self._store.delete(self._key)

    def append(
        self,
        user_text: str,
        reply: str,
        *,
        tool_outputs: Sequence[str] | None = None,
        untrusted: bool = False,
    ) -> None:
        from hearth_nb.tracing import current_turn

        user_text = redact_secrets(user_text)
        reply = redact_secrets(reply)
        parts = _untrusted_parts(reply, tool_outputs or ())
        if parts is None and untrusted:
            parts = ("", reply.strip())
        turn = current_turn()
        if turn is not None:
            user_text = turn.redact_fill(user_text)
            reply = turn.redact_fill(reply)
            if parts is not None:
                parts = (turn.redact_fill(parts[0]), turn.redact_fill(parts[1]))
        if parts is None:
            user_text, stored = _fit_plain(user_text, reply, self._max_chars)
            stored_untrusted = False
        else:
            tool_text, reply_text = parts
            user_text, stored = _fit_untrusted(user_text, tool_text, reply_text, self._max_chars)
            stored_untrusted = True
        # Always keep the pair. A missing assistant half makes _recent_turns drop the chat.
        if not user_text and not stored:
            return
        with self._store.transaction():
            session = self._store.load(self._key) or Session(key=self._key)
            session.add_message("user", user_text, **{_UNTRUSTED: False})
            session.add_message("assistant", stored, **{_UNTRUSTED: stored_untrusted})
            session.messages = _recent_turns(session.messages, self._max_chars)
            self._store.save(session)


def _fit_plain(user_text: str, reply: str, max_chars: int) -> tuple[str, str]:
    if max_chars < 1:
        return "", ""
    user_text = user_text[: max_chars - min(len(reply), max_chars // 2)]
    reply = reply[: max_chars - len(user_text)]
    return user_text, reply


def _fit_untrusted(user_text: str, tool_text: str, reply: str, max_chars: int) -> tuple[str, str]:
    """Keep a closed fence inside ``max_chars``. The reply is kept; the page is what shrinks."""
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
    return user_text, _fence_tool_and_reply(tool_text, reply, max_chars - len(user_text))

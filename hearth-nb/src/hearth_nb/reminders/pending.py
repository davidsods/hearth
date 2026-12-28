"""HEA-664: the request behind Hearth's own question about a time, so that "tomorrow at 3 pm" answers it."""

from __future__ import annotations

import time

from hearth_nb.reminders.when import ASK_TIME, read_answer, split_request, without_time

_KEPT_S = 600.0
_MAX = 128
_ANYONE = "*"
_asked: dict[tuple[str, str], tuple[str, float]] = {}


def remember(chat_id: str, user_id: str | None, request: str) -> None:
    """Keep "remind me to X" (with the day, if one was given) for the person who asked."""
    forget(chat_id, user_id)
    while len(_asked) >= _MAX:
        _asked.pop(next(iter(_asked)))
    _asked[str(chat_id), str(user_id or "")] = (request, time.monotonic() + _KEPT_S)


def remember_unfinished(chat_id: str, user_id: str | None, *, title: str, request: str, question: str) -> None:
    """After a question about the time: keep the task, and the day if only the clock time is missing."""
    task, when = split_request(request) or (without_time(title), "")
    remember(chat_id, user_id, f"remind me to {task} {when}".rstrip() if question == ASK_TIME else f"remind me to {task}")


def remember_from_tool(chat_id: str, *, title: str, request: str, question: str) -> None:
    """The tool doesn't know who is asking, so this is only for chats with one person."""
    if not str(chat_id).startswith("-"):  # Telegram group ids are negative
        remember_unfinished(chat_id, _ANYONE, title=title, request=request, question=question)


def forget(chat_id: str, user_id: str | None) -> None:
    for user in (str(user_id or ""), _ANYONE):
        _asked.pop((str(chat_id), user), None)


def answered_request(chat_id: str, user_id: str | None, text: str) -> str | None:
    """The whole request, when this message is only a time and Hearth just asked for one."""
    entries = [_asked.get((str(chat_id), user)) for user in (str(user_id or ""), _ANYONE)]
    kept = next((request for entry in entries if entry for request, until in [entry] if time.monotonic() <= until), None)
    answer = read_answer(text)
    if kept is None or answer is None:
        forget(chat_id, user_id)  # any other message means the conversation moved on
        return None
    return f"{kept} {answer}"

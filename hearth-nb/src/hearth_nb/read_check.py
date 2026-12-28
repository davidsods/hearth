"""HEA-625: in a live chat, an answer about the user's mail or calendar must match what was read in that turn.

The local model sometimes answers without calling the reader it was offered: it invents an inbox, or says that it has no access.
Code then makes the read. The model's answer is sent only if it fits what was found; otherwise the reply is a list of what was found.
Unattended runs have their own runner, ``ReadFirstRunner``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from nanobot.agent.context_governance import ModelRequestState
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.providers.base import LLMResponse, ToolCallRequest

from hearth_nb.calendar_read import CALENDAR_READ_TOOL_NAMES
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.mail import MAIL_READ_TOOL_NAMES
from hearth_nb.mail.runtime import sender_asked_about
from hearth_nb.reminders.runtime import default_user_timezone

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext

_SHOWN = 10
_READERS = {"mail": MAIL_READ_TOOL_NAMES, "calendar": CALENDAR_READ_TOOL_NAMES}
_HOW_TO = re.compile(r"^\W*(?:please |can you |could you )?(?:how (?:do|can|to|does|should|would)|explain|(?:tell|show|teach) me how|what(?:'s| is) the (?:best|easiest) way)\b", re.IGNORECASE)
_PASTED = re.compile(r"\n.{0,200}\S.{40}", re.DOTALL)
_SEARCH_FOR = re.compile(r"\bsearch\s+(?:my\s+)?(?:mail|e-?mails?|inbox)\s+for\s+(?:(?:the|an?|any|e-?mails?|messages?|about|from|with)\s+)*([^?!.,;\n]{2,60})", re.IGNORECASE)
_FROM = re.compile(r"\b(?:e-?mails?|messages?)\s+from\s+((?:the\s+|my\s+)?[\w.'\-@]+(?:\s+[A-Z][\w.'\-]+)?)")
# The marker line is scrubbed from email text, so an email can't add a row of its own.
_ROW = re.compile(r"^HEARTH_UNTRUSTED_EMAIL_START_\w+\nFrom: (?P<sender>.*)\nSubject: (?P<subject>.*)\nDate: (?P<date>.*)\nID: .*(?:\n\n(?P<body>(?s:.*?))\nHEARTH_UNTRUSTED_EMAIL_END_)?", re.MULTILINE)
_COMMON_FIRST = frozenset({"the", "your", "our", "team"})
_EVENT = re.compile(r"^- (?P<title>(['\"]).*?\2): ", re.MULTILINE)
_ADDRESS = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
_CLOCK = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b", re.IGNORECASE)
_QUOTED = re.compile(r"[\"“]([^\"“”\n]{4,200})[\"”]")
_FIELD = re.compile(r"\b(?P<field>From|Subject|Sender)\W{0,3}:\W{0,4}(?P<value>[^\n|]{2,200})", re.IGNORECASE)
_ITEM = re.compile(r"^\s*(?:[-•*]|\d{1,2}[.)])\s+\W*(?P<name>[^\n]{2,200})", re.MULTILINE)
# A list entry that names an email: numbered, or starting in bold or quotes. Labels ("Date:") and offers ("Open one of them") are not.
_ENTRY = re.compile(
    r"^\s*(?:\d{1,2}[.)]\s+|[-•*]\s+(?=[^\w\n]{0,4}(?:\*\*|[\"“])))(?!\W*(?:from|to|sender|subject|date|status|read|unread|open|search|check|draft|reply|flag|look|help|mark|summari[sz]e|show|find|tell)\b)(?P<name>[^\n]{2,200})",
    re.MULTILINE | re.IGNORECASE,
)
_TELLS_TEXT = re.compile(r"\b(?:snippet|attached|says|said|asks|asked|asking|mentions|mentioned|wants)\b", re.IGNORECASE)
# "I don't have any emails from Dana" or "I can't check your calendar", when the read did find something.
_DENIES = re.compile(
    r"\b(?:no|not|never|cannot|unable|(?:do|did|ca|could|is|are|was|were|have|has)n['’]?t)\b(?:\W+\w+){0,5}?\W+(?:e-?mails?|mail(?:box)?|inbox|messages?|access|calendars?|events?|send|sent)\b",
    re.IGNORECASE,
)
_LATEST = re.compile(r"\b(?:latest|newest|most recent)\b(?=\W+(?:e-?mail|message|one|of|among|is|was|from)\b|\))", re.IGNORECASE)
# "There are no events at noon" is part of a good answer that names the day's events. Not being able to look is not.
_NO_ACCESS = re.compile(r"\b(?:no|not|cannot|unable|(?:do|did|ca|could|is|are)n['’]?t)\b(?:\W+\w+){0,4}?\W+(?:access|check|see|read|view|open|connect\w*)\b", re.IGNORECASE)
# A short answer that only says the time is free.
_FREE = re.compile(r"\b(?:free|clear|open|no events|nothing)\b", re.IGNORECASE)
_MORE = re.compile(r"\b(?:but|except|however|only|until|although|though|access|can(?:no|['’])t|unable|not)\b|[\"“*:;]|n['’]t\b", re.IGNORECASE)


def source_to_check(ctx: TurnContext) -> str:
    """"mail" or "calendar" when the turn was routed to that reader, else ""."""
    from hearth_nb.intent_router import TurnIntent

    if ctx.doc_view is not None or ctx.file_context or _HOW_TO.search(ctx.user_text) or _PASTED.search(ctx.user_text.strip()):
        return ""  # advice, or text that the user supplied
    return {TurnIntent.MAIL_READ: "mail", TurnIntent.CALENDAR_READ: "calendar"}.get(ctx.turn_route.turn_intent, "")


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _in(part: str, whole: str) -> bool:
    return bool(part) and f" {part} " in f" {whole} "


def _clocks(text: str) -> set[tuple[int, int, str]]:
    text = re.sub(r"\bmidnight\b", "12 am", re.sub(r"\bnoon\b", "12 pm", text, flags=re.IGNORECASE), flags=re.IGNORECASE)
    return {(int(hour), int(minute or 0), half.lower()) for hour, minute, half in _CLOCK.findall(text)}


def _name(sender: str) -> str:
    return re.sub(r"\s*<.*", "", sender).strip(" \"'") or sender.strip()


def _known(rows: list[dict[str, str]]) -> list[str]:
    """Subjects, sender names, and first names."""
    names = [_plain(_name(row["sender"])) for row in rows]
    first = [word for name in names if len(word := name.split(" ")[0]) > 2 and word not in _COMMON_FIRST]
    return list(filter(None, [*(_plain(row["subject"]) for row in rows), *names, *first]))


def _mail_fits(reply: str, asked: str, read: str) -> bool:
    rows = [match.groupdict() for match in _ROW.finditer(read)]
    known, said, everything = _known(rows), _plain(reply), _plain(f"{read}\n{asked}")
    text = {word for row in rows for word in _plain(row["body"] or "").split() if len(word) > 3}
    named = any(_in(part, said) for part in known) or len(text & set(said.split())) > 1  # or it tells what the opened email says
    if not named or not {one.casefold() for one in _ADDRESS.findall(reply)} <= {one.casefold() for one in _ADDRESS.findall(f"{read}\n{asked}")}:
        return False
    subjects = [_plain(row["subject"]) for row in rows]
    # "Those are not bills" or "I can't see the text" is fine in an answer that names what was found.
    if _DENIES.search(reply) and not any(_in(part, said) for part in subjects) or any(not _in(_plain(one), everything) for one in _QUOTED.findall(reply)):
        return False
    for one in _FIELD.finditer(reply):
        if not any(_in(part, _plain(one["value"])) for part in (subjects if one["field"].lower() == "subject" else known)):
            return False
    if not _latest_fits(reply, rows):
        return False
    entries = [_plain(one) for one in _ENTRY.findall(reply)]
    if len(entries) > 1 and not all(any(_in(part, one) for part in known) for one in entries):
        return False  # a list of emails with one that wasn't found
    return bool(text) or not _TELLS_TEXT.search(reply)


def _latest_fits(reply: str, rows: list[dict[str, str]]) -> bool:
    """An email that is called the latest one is the newest that was found, or the newest from its sender when that is what it says."""
    from hearth_nb.relationship_context import _when

    tz = ZoneInfo(default_user_timezone())
    dated = [(when, row) for row in rows if (when := _when(row["date"], tz))]
    about: list[tuple[datetime, dict[str, str]]] = []
    for line in reply.splitlines():
        said = _plain(line)
        # "It's the most recent of the three" is about the email named last.
        by_subject = [one for one in dated if _in(_plain(one[1]["subject"]), said)]
        about = by_subject or [one for one in dated if any(_in(part, said) for part in _known([one[1]]))] or about
        if not _LATEST.search(line) or not about:
            continue
        senders = {one[1]["sender"] for one in about}
        pool = [one for one in dated if one[1]["sender"] in senders] if re.search(r"\b(?:latest|newest|most recent)\W+(?:e-?mail|message|one)\W+from\b", line, re.IGNORECASE) else dated
        if max(pool, key=lambda one: one[0])[0] not in {one[0] for one in about}:
            return False
    return True


def _calendar_fits(reply: str, asked: str, read: str) -> bool:
    titles, said = [_plain(match["title"]) for match in _EVENT.finditer(read)], _plain(reply)
    # "A workshop at 3 PM" is enough for "Clover workshop".
    named = any(_in(part, said) for title in titles for part in (title, *(word for word in title.split() if len(word) > 4)))
    if _NO_ACCESS.search(reply) or not named or not _clocks(reply) <= _clocks(f"{read}\n{asked}"):
        return False
    everything = _plain(f"{read}\n{asked}")
    names = [*_QUOTED.findall(reply), *(re.split(r"\*\*|:| [–—-] | \(| at | from ", one)[0] for one in _ITEM.findall(reply) if "?" not in one)]  # questions back to the user aren't events
    return all(_in(_plain(one), everything) or not _plain(one) or _clocks(one) for one in names)


def _mail_list(read: str) -> str:
    from hearth_nb.relationship_context import _clean, _day, _when

    tz = ZoneInfo(default_user_timezone())
    now, lines, body = datetime.now(tz), [], ""
    for row in _ROW.finditer(read):
        when = _when(row["date"], tz)
        lines.append(f"• {f'{_day(when, now)}, ' if when else ''}{_clean(_name(row['sender']), 60) or 'unknown sender'}: “{_clean(row['subject'], 120) or 'no subject'}”")
        body = row["body"] or body
    lines = list(dict.fromkeys(lines))
    more = [f"And {len(lines) - _SHOWN} more."] if len(lines) > _SHOWN else []
    found = [f"I found {len(lines)} email{'s' if len(lines) != 1 else ''} in Mail:", *lines[:_SHOWN], *more, ""]
    if body:
        return "\n".join([*found, "The one I opened says:", *(f"> {line}" for line in filter(None, (_clean(part, 600) for part in body.splitlines()[:20])))])
    return "\n".join([*found, "I only read the senders and subjects, not the text of the emails."])


def _event_list(read: str, note: str) -> str:
    """Titles, times and places. Notes, links and guests are other people's text, so they are left out."""
    lines = [line for line in read.splitlines() if line.startswith("- ") or re.match(r"\d+ event\(s\) for |You're not fully free", line)]
    return "\n".join(dict.fromkeys(filter(None, [*lines, note])))


def checked_reply(source: str, asked: str, reply: str, results: list[str]) -> str:
    """The model's answer if it fits what was read, else what was read."""
    read = "\n".join(results)
    if source == "mail":
        if _ROW.search(read):
            return reply if _mail_fits(reply, asked, read) else _mail_list(read)
        if any(one.startswith("No matching messages") for one in results):
            return "I found no messages in Mail that match."
    else:
        if _EVENT.search(read):
            fits = _calendar_fits(reply, asked, read)
            note = next((line for line in reversed(read.splitlines()) if line.startswith("This is only your ")), "")
            return _event_list(read, note) if not fits else f"{reply}\n\n{note}" if note and note not in reply else reply
        if empty := next((one for one in reversed(results) if one.startswith(("No events on your calendar", "You look free"))), ""):
            plain = len(reply) < 120 and _FREE.search(reply) and not _MORE.search(reply) and _clocks(reply) <= _clocks(f"{read}\n{asked}")
            return reply if plain else empty
    # Permission missing, not available, or turned off: the reader's own words say which.
    said = next((one for one in reversed(results) if one and not one.startswith("TOOL_ERROR")), "")
    return said or f"I couldn't check your {source} this time, so I can't say."


class LiveReadRunner(AgentRunner):
    def __init__(self, source: str, text: str, state: TurnIntegrityState) -> None:
        super().__init__()
        self._source, self._text, self._integrity = source, text, state
        self._forced = False

    def _results(self) -> list[str]:
        return [record.content for record in self._integrity.tool_results if record.name in _READERS[self._source]]

    def _sender(self) -> str:
        match = _FROM.search(self._text)
        return sender_asked_about(self._text) or (re.sub(r"^(?:the|my)\s+", "", match.group(1), flags=re.IGNORECASE) if match else "")

    def _missed(self, results: list[str]) -> bool:
        """No read worked, or the model's own search for a sender found nothing. It may have asked for too much at once."""
        empty = ("TOOL_ERROR", "No matching messages") if self._source == "mail" and self._sender() else "TOOL_ERROR"
        return all(one.startswith(empty) for one in results)

    def _call(self, offered: set[str]) -> ToolCallRequest | None:
        """The read that this request needs, made with one of the tools the model was offered."""
        if self._source == "calendar":
            name, args = "list_calendar_events", {}  # it takes the day from the request
        elif sender := self._sender():
            name, args = "mail_search", {"sender": sender}
        elif topic := _SEARCH_FOR.search(self._text):
            name, args = "mail_search", {"query": topic.group(1).strip()}
        else:
            name, args = "mail_list_recent", {}
        return ToolCallRequest(uuid4().hex, name, args) if name in offered else None

    async def _invoke_model(
        self, spec: AgentRunSpec, state: ModelRequestState, kwargs: dict[str, Any],
        *, record_timing: Callable[[LLMResponse], None] | None = None,
    ) -> LLMResponse:
        response = await super()._invoke_model(spec, state, kwargs, record_timing=record_timing)
        if response.should_execute_tools or response.finish_reason in {"error", "refusal", "content_filter"}:
            return response
        results = self._results()
        if not self._forced and kwargs.get("tools") and self._missed(results):
            self._forced = True
            if call := self._call(set(spec.tools.tool_names)):
                return LLMResponse(content=None, tool_calls=[call], finish_reason="tool_calls", usage=response.usage)
        reply = checked_reply(self._source, self._text, response.content or "", results)
        return response if reply == response.content else LLMResponse(reply, usage=response.usage)

"""HEA-233: read-only meeting prep brief (Calendar, Mail, Notes, people memory)."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from hearth_nb.calendar_read import (
    CalendarEvent,
    CalendarQuery,
    list_events_for_query,
    parse_calendar_query,
)
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.flags import flag_env_value
from hearth_nb.mail.runtime import (
    MailListResult,
    MailMessageRow,
    search_mail,
)
from hearth_nb.notebook.backend import HearthDbNotebookBackend, NotebookBackend
from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.notebook.runtime import notebook_backend_from_env
from hearth_nb.notebook.store import get_person_by_name, save_note, search_notes, upsert_person
from hearth_nb.reminders.runtime import default_user_timezone

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_MEETING_PREP_ENABLED"
TOOL_NAME = "meeting_prep_brief"
WORD_LIMIT = 250
_CLOCK_IN_TEXT = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\b", re.IGNORECASE)

_PREP_CUE = re.compile(
    r"\b(?:prep(?:are)?(?:\s+me)?\s+for|brief\s+me\s+for|meeting\s+prep(?:\s+for)?)\b",
    re.IGNORECASE,
)
_NEXT_MEETING = re.compile(r"\bnext\s+meeting\b", re.IGNORECASE)
_NAMED_MEETING = re.compile(
    r"\b(?:for|about)\s+(?:my\s+)?(?P<title>.+?)\s+meet(?:ing)?\b",
    re.IGNORECASE,
)
_OPEN_THREAD = re.compile(
    r"\b(?:follow[- ]?up|action item|waiting on|open thread|still need|outstanding)\b",
    re.IGNORECASE,
)
_FORBIDDEN_WRITE = re.compile(
    r"\b(?:send|reply|forward|draft|write|cancel)\b",
    re.IGNORECASE,
)
_WITHHELD_SUBJECT = "(subject withheld)"


@dataclass
class _ReadOnlyNotebookHandle:
    _conn: sqlite3.Connection
    _lock: threading.RLock


@dataclass(frozen=True)
class _PrepTarget:
    kind: Literal["clock", "next", "title"]
    label: str
    title_hint: str | None = None


def nb_meeting_prep_enabled() -> bool:
    return flag_env_value(FLAG)


def user_message_requests_meeting_prep(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped or not nb_meeting_prep_enabled():
        return False
    if _FORBIDDEN_WRITE.search(stripped) and not _PREP_CUE.search(stripped):
        return False
    if _PREP_CUE.search(stripped) or _NEXT_MEETING.search(stripped):
        return True
    return _NAMED_MEETING.search(stripped) is not None


def _parse_target(text: str) -> _PrepTarget:
    if _NEXT_MEETING.search(text):
        return _PrepTarget("next", "your next meeting")
    named = _NAMED_MEETING.search(text)
    if named:
        title = " ".join(named.group("title").split())
        return _PrepTarget("title", f'"{title}"', title_hint=title)
    query = parse_calendar_query(text, tz_name=default_user_timezone())
    if query.label:
        return _PrepTarget("clock", query.label.strip(), title_hint=None)
    return _PrepTarget("clock", "that time")


def _format_short_date(raw: str) -> str:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return f"{dt.strftime('%b')} {dt.day}"
    except ValueError:
        chunk = raw[:10]
        return chunk if chunk else "recent"


def _note_title(body: str) -> str:
    line = body.split("\n", 1)[0].strip()
    return (line[:60] + "…") if len(line) > 60 else (line or "note")


def _notes_for_attendee(store, name: str, *, limit: int = 3) -> list:
    tokens = [part.casefold() for part in name.split() if part.strip()]
    if not tokens:
        return []
    hits = search_notes(store, name, limit=limit * 4)
    filtered = [note for note in hits if all(token in note.body.casefold() for token in tokens)]
    return filtered[:limit]


def _parse_mail_date(raw: str) -> datetime:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def _sender_matches_name(sender: str, name: str) -> bool:
    tokens = [part.casefold() for part in name.split() if part.strip()]
    if not tokens:
        return False
    hay = sender.casefold()
    return all(token in hay for token in tokens)


def _safe_mail_subject(raw: str) -> str:
    cleaned = sanitize_document_text(raw)
    return cleaned if cleaned else _WITHHELD_SUBJECT


def _notebook_db_path(data_dir: Path) -> Path:
    from hearth_nb.document_memory import resolve_hearth_db_path

    override = os.environ.get("HEARTH_HEARTH_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return resolve_hearth_db_path(data_dir)


def _notebook_backend_readonly(data_dir: Path) -> NotebookBackend | None:
    """Open notes/people tables read-only; never create or migrate ``hearth.db``."""
    db_path = _notebook_db_path(data_dir)
    if not db_path.is_file():
        return None
    from hearth_nb.store.db import lookup_hearth_handle

    shared = lookup_hearth_handle(db_path)
    if shared is not None:
        return HearthDbNotebookBackend(
            _ReadOnlyNotebookHandle(_conn=shared.conn, _lock=shared.lock)
        )
    conn = sqlite3.connect(
        f"file:{db_path.expanduser().resolve()}?mode=ro",
        uri=True,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    handle = _ReadOnlyNotebookHandle(conn=conn, _lock=threading.RLock())
    return HearthDbNotebookBackend(handle)


def _mail_rows_for_attendee(name: str, result: MailListResult) -> tuple[MailMessageRow, ...]:
    if result.permission != "granted":
        return ()
    hits = [row for row in result.messages if _sender_matches_name(row.sender, name)]
    hits.sort(key=lambda row: _parse_mail_date(row.date), reverse=True)
    return tuple(hits)


def _open_thread_from_mail(rows: tuple[MailMessageRow, ...]) -> str | None:
    for row in rows:
        hay = f"{row.subject} {row.snippet}"
        safe_subj = _safe_mail_subject(row.subject)
        if safe_subj == _WITHHELD_SUBJECT:
            continue
        if _OPEN_THREAD.search(hay) or row.subject.lower().startswith("re:"):
            return f"{safe_subj} (source: email)"
    return None


def _open_thread_from_notes(matches: list) -> str | None:
    for note in matches:
        if _OPEN_THREAD.search(note.body):
            return f"{_note_title(note.body)} (source: note)"
    return None


def _nearest_event(events: tuple[CalendarEvent, ...], *, ref: datetime) -> CalendarEvent | None:
    if not events:
        return None
    future = [e for e in events if e.start_local >= ref]
    pool = future or list(events)
    return min(pool, key=lambda e: abs((e.start_local - ref).total_seconds()))


def _pick_event(
    *,
    text: str,
    target: _PrepTarget,
    ref: datetime,
    tz: ZoneInfo,
) -> tuple[CalendarEvent | None, CalendarEvent | None, CalendarListResultView]:
    day_query = parse_calendar_query(text, tz_name=str(tz.key), reference_utc=ref)
    day_events = list_events_for_query(day_query)
    cal_perm = day_events.permission
    cal_detail = day_events.detail

    if target.kind == "next":
        horizon_end = ref + timedelta(days=7)
        wide = CalendarQuery(ref, horizon_end, "next 7 days", False, resolved=True)
        horizon = list_events_for_query(wide)
        cal_perm = horizon.permission if cal_perm == "granted" else cal_perm
        cal_detail = cal_detail or horizon.detail
        candidates = tuple(e for e in horizon.events if e.start_local >= ref)
        chosen = candidates[0] if candidates else None
        return chosen, _nearest_event(candidates, ref=ref), CalendarListResultView(cal_perm, cal_detail)

    if target.kind == "title" and target.title_hint:
        hint = target.title_hint.casefold()
        pool = day_events.events
        if not pool:
            wide = CalendarQuery(
                datetime.combine(ref.date(), dt_time(0, 0), tzinfo=tz),
                ref + timedelta(days=14),
                "two weeks",
                False,
            )
            pool = list_events_for_query(wide).events
        for ev in pool:
            if hint in ev.title.casefold():
                return ev, ev, CalendarListResultView(cal_perm, cal_detail)
        return None, _nearest_event(pool, ref=ref), CalendarListResultView(cal_perm, cal_detail)

    # clock / default window from parse_calendar_query
    slot_events = day_events.events
    if slot_events:
        return slot_events[0], slot_events[0], CalendarListResultView(cal_perm, cal_detail)
    whole_day = parse_calendar_query(f"today {text}", tz_name=str(tz.key), reference_utc=ref)
    if "today" not in text.lower():
        whole_day = parse_calendar_query("today", tz_name=str(tz.key), reference_utc=ref)
    all_day = list_events_for_query(whole_day)
    return None, _nearest_event(all_day.events, ref=ref), CalendarListResultView(cal_perm, cal_detail)


@dataclass(frozen=True)
class CalendarListResultView:
    permission: str
    detail: str | None


def _attendee_names(event: CalendarEvent) -> list[str]:
    names: list[str] = []
    if event.organizer:
        names.append(event.organizer.strip())
    for raw in event.attendees:
        label = raw.strip()
        if label and label not in names:
            names.append(label)
    return names


def _mail_for_name(name: str) -> MailListResult:
    token = name.split()[-1] if name.split() else name
    return search_mail(query=token, limit=20)


def _no_meeting_line(user_text: str, target: _PrepTarget) -> str:
    clock = _CLOCK_IN_TEXT.search(user_text or "")
    if clock is not None:
        hour = int(clock.group(1))
        minute = clock.group(2)
        meridian = clock.group(3).upper()
        when = f"{hour}" + (f":{minute}" if minute else "") + f" {meridian}M"
        return f"I don't see a meeting at {when}."
    if target.kind == "next":
        return "I don't see an upcoming meeting on your calendar."
    if target.kind == "title" and target.title_hint:
        return f"I don't see a meeting called {target.title_hint!r}."
    return f"I don't see a meeting at {target.label}."


def word_count(text: str) -> int:
    return len(text.split())


def _permission_lines(calendar: CalendarListResultView, mail: MailListResult) -> list[str]:
    lines: list[str] = []
    if calendar.permission != "granted" and calendar.detail:
        lines.append(calendar.detail.strip())
    if mail.permission != "granted" and mail.detail:
        lines.append(mail.detail.strip())
    return lines


def _format_when(event: CalendarEvent) -> str:
    if event.all_day:
        return "all day"
    start = event.start_local.strftime("%I:%M %p").lstrip("0")
    end = event.end_local.strftime("%I:%M %p").lstrip("0")
    return f"{start} – {end}"


def build_meeting_prep_brief(
    user_text: str,
    *,
    data_dir: Path,
    reference_utc: datetime | None = None,
) -> str:
    tz = ZoneInfo(default_user_timezone())
    ref = (reference_utc or datetime.now(tz=tz)).astimezone(tz)
    target = _parse_target(user_text)
    event, nearest, cal_view = _pick_event(text=user_text, target=target, ref=ref, tz=tz)

    if cal_view.permission != "granted" and cal_view.detail:
        if event is None:
            lines = [cal_view.detail.strip(), "I couldn't read Calendar to prep that meeting."]
            return _cap_words("\n".join(lines))

    preamble = _permission_lines(cal_view, MailListResult((), "granted"))
    if event is None:
        nearest_when = ""
        if nearest is not None:
            nearest_when = (
                f" Nearest on your calendar: {nearest.title!r} at "
                f"{nearest.start_local.strftime('%I:%M %p').lstrip('0')} (source: calendar)."
            )
        body = _no_meeting_line(user_text, target) + nearest_when
        if preamble:
            body = "\n".join(preamble + [body])
        return _cap_words(body)

    when = _format_when(event)
    lines: list[str] = preamble.copy()
    lines.append(f"Meeting prep: {event.title!r} — {when} (source: calendar)")
    if event.location:
        loc = sanitize_document_text(event.location)
        if loc:
            lines.append(f"Where: {loc} (source: calendar)")
    attendees = _attendee_names(event)
    if attendees:
        lines.append("Attending: " + ", ".join(attendees))
    else:
        lines.append("Attending: (no attendees listed on the event)")

    notebook = _notebook_backend_readonly(data_dir) if nb_notes_enabled() else None

    for name in attendees:
        section: list[str] = [f"\n{name}"]
        mail_result = _mail_for_name(name)
        if mail_result.permission != "granted":
            preamble_line = mail_result.detail
            if preamble_line and preamble_line not in lines:
                lines.insert(0, preamble_line)
        hits = _mail_rows_for_attendee(name, mail_result) if mail_result.permission == "granted" else ()
        notes = _notes_for_attendee(notebook, name) if notebook is not None else []
        has_mail = bool(hits)
        has_notes = bool(notes)
        if hits:
            row = hits[0]
            subj = _safe_mail_subject(row.subject)
            section.append(f"- Last email: {_format_short_date(row.date)} — {subj!r} (source: email)")
        if notes:
            section.append(f"- Note: {_note_title(notes[0].body)} (source: note)")
        thread = _open_thread_from_mail(hits) or _open_thread_from_notes(notes)
        if thread:
            section.append(f"- Open thread: {thread}")
        if not has_mail and not has_notes:
            section.append("- no recent contact found")
        if notebook is not None:
            person = get_person_by_name(notebook, name)
            if person is not None and person.how_you_know:
                rel = sanitize_document_text(person.how_you_know)
                if rel:
                    section.append(f"- People memory: {rel} (source: people memory)")

        lines.extend(section)

    logger.info(
        "meeting_prep action=brief attendees=%d status=ok",
        len(attendees),
    )
    return _cap_words("\n".join(lines))


def _cap_words(text: str) -> str:
    words = text.split()
    if len(words) <= WORD_LIMIT:
        return text.strip()
    return " ".join(words[:WORD_LIMIT]).rstrip() + "…"


def handle_meeting_prep_turn(
    user_text: str,
    *,
    data_dir: Path,
    reference_utc: datetime | None = None,
) -> str | None:
    if not user_message_requests_meeting_prep(user_text):
        return None
    return build_meeting_prep_brief(
        user_text,
        data_dir=data_dir,
        reference_utc=reference_utc,
    )


def seed_meeting_prep_eval_fixtures(
    *,
    data_dir: Path,
    notes: list[str] | None,
    people: list[dict[str, str]] | None,
) -> None:
    """Hermetic eval: seed notebook notes and people rows (synthetic only)."""
    if not notes and not people:
        return
    from hearth_nb.notebook.flags import HEARTH_NB_NOTES_ENABLED_ENV
    import os

    os.environ.setdefault(HEARTH_NB_NOTES_ENABLED_ENV, "1")
    store = notebook_backend_from_env(data_dir)
    for body in notes or []:
        save_note(
            store,
            body=body,
            source_chat_id="eval",
            source_message_id=None,
        )
    for row in people or []:
        upsert_person(
            store,
            name=str(row.get("name") or ""),
            relationship=str(row.get("relationship") or "") or None,
            how_you_know=str(row.get("how_you_know") or "") or None,
            preferences=None,
            phone=None,
            address=None,
            source_chat_id="eval",
            source_message_id=None,
        )
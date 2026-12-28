"""HEA-233: read-only meeting prep brief (Calendar, Mail, Notes, people memory)."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from collections import Counter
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
from hearth_nb.google.calendar_sanitize import scrub_forged_calendar_markers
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
_AGENDA_WORD_LIMIT = 80
_CHOICE_AGENDA_WORD_LIMIT = 12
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


def _find_events(
    *,
    text: str,
    target: _PrepTarget,
    ref: datetime,
    tz: ZoneInfo,
) -> tuple[tuple[CalendarEvent, ...], CalendarEvent | None, CalendarListResultView]:
    if target.kind == "title" and target.title_hint:
        when = _NAMED_MEETING.sub(" ", text, count=1)
        query = parse_calendar_query(when, tz_name=str(tz.key), reference_utc=ref)
        wide = CalendarQuery(
            datetime.combine(ref.date(), dt_time(0, 0), tzinfo=tz),
            ref + timedelta(days=14),
            "two weeks",
            False,
        )
        # The calendar parser defaults to today when the request only supplies a name.
        if query.label == "today" and not re.search(r"\b(?:today|tonight)\b", when, re.IGNORECASE):
            query = wide
        result = list_events_for_query(query)
        pool = result.events
        if not pool and query != wide:
            result = list_events_for_query(wide)
            pool = result.events
        hint = target.title_hint.casefold()
        matches = tuple(ev for ev in pool if hint in _calendar_text(ev.title).casefold())
        return matches, _nearest_event(pool, ref=ref), CalendarListResultView(result.permission, result.detail)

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
        first = _nearest_event(candidates, ref=ref)
        matches = tuple(e for e in candidates if first and e.start_local == first.start_local)
        return matches, None, CalendarListResultView(cal_perm, cal_detail)

    # clock / default window from parse_calendar_query
    slot_events = day_events.events
    if slot_events:
        return slot_events, None, CalendarListResultView(cal_perm, cal_detail)
    whole_day = parse_calendar_query(f"today {text}", tz_name=str(tz.key), reference_utc=ref)
    if "today" not in text.lower():
        whole_day = parse_calendar_query("today", tz_name=str(tz.key), reference_utc=ref)
    all_day = list_events_for_query(whole_day)
    return (), _nearest_event(all_day.events, ref=ref), CalendarListResultView(cal_perm, cal_detail or all_day.detail)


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
    if calendar.detail:  # no access, or one connected calendar is missing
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


def _calendar_text(text: str | None) -> str:
    return scrub_forged_calendar_markers(sanitize_document_text(text or ""))


def _event_title(event: CalendarEvent) -> str:
    return " ".join(_calendar_text(event.title).split()) or "[event]"


@dataclass(frozen=True)
class MeetingPrepChoices:
    events: tuple[CalendarEvent, ...]
    calendar: CalendarListResultView

    def prompt(self, *, allow_selection: bool = True) -> str:
        lines = _permission_lines(self.calendar, MailListResult((), "granted"))
        instruction = (
            "Reply with its number." if allow_selection else "Ask again with the meeting title or time."
        )
        lines.append(f"I found several matching meetings. Which meeting should I prep you for? {instruction}")
        labels = []
        for event in self.events:
            date = event.start_local.strftime("%a, %b %d")
            details = " ".join(_calendar_text(event.location or event.organizer).split())
            label = f"{_event_title(event)} — {date}, {_format_when(event)}"
            labels.append(f"{label} — {details}" if details else label)
        counts = Counter(labels)
        agendas = [" ".join(_calendar_text(event.notes).split()) for event in self.events]
        expanded = []
        for event, label, agenda in zip(self.events, labels, agendas):
            extra = []
            if counts[label] > 1:
                if event.location and (organizer := " ".join(_calendar_text(event.organizer).split())):
                    extra.append(organizer)
                if agenda:
                    # Skip shared boilerplate so the snippet reaches the differing agenda text.
                    shared = max(
                        (
                            os.path.commonprefix((agenda, text))
                            for other, text in zip(labels, agendas)
                            if other == label and text != agenda
                        ),
                        key=len,
                        default="",
                    )
                    start = 0
                    if len(shared.split()) >= _CHOICE_AGENDA_WORD_LIMIT:
                        start = shared.rfind(" ") + 1
                    snippet = _cap_words(agenda[start:], limit=_CHOICE_AGENDA_WORD_LIMIT)
                    extra.append(f"Agenda: {'…' if start else ''}{snippet}")
                if link := " ".join(_calendar_text(event.url).split()):
                    extra.append(link)
            expanded.append(" — ".join([label, *extra]))
        counts = Counter(expanded)
        for number, (event, label) in enumerate(zip(self.events, expanded), 1):
            if counts[label] > 1:
                attendees = [
                    name for raw in event.attendees if (name := " ".join(_calendar_text(raw).split()))
                ]
                if attendees:
                    label += f" — Attendees: {', '.join(attendees)}"
            lines.append(f"{number}. {label}")
        return "\n".join(lines)

    def brief(self, number: int, *, data_dir: Path) -> str:
        return _render_meeting_prep_brief(self.events[number - 1], calendar=self.calendar, data_dir=data_dir)


def prepare_meeting(
    user_text: str,
    *,
    data_dir: Path,
    reference_utc: datetime | None = None,
) -> str | MeetingPrepChoices:
    tz = ZoneInfo(default_user_timezone())
    ref = (reference_utc or datetime.now(tz=tz)).astimezone(tz)
    target = _parse_target(user_text)
    matches, nearest, cal_view = _find_events(text=user_text, target=target, ref=ref, tz=tz)

    if not matches and cal_view.permission != "granted" and cal_view.detail:
        lines = [cal_view.detail.strip(), "I couldn't read Calendar to prep that meeting."]
        return _cap_words("\n".join(lines))

    if not matches:
        preamble = _permission_lines(cal_view, MailListResult((), "granted"))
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

    if len(matches) > 1:
        return MeetingPrepChoices(matches, cal_view)
    return _render_meeting_prep_brief(matches[0], calendar=cal_view, data_dir=data_dir)


def build_meeting_prep_brief(
    user_text: str,
    *,
    data_dir: Path,
    reference_utc: datetime | None = None,
) -> str:
    result = prepare_meeting(user_text, data_dir=data_dir, reference_utc=reference_utc)
    return result.prompt() if isinstance(result, MeetingPrepChoices) else result


def _render_meeting_prep_brief(
    event: CalendarEvent,
    *,
    calendar: CalendarListResultView,
    data_dir: Path,
) -> str:
    when = _format_when(event)
    lines = _permission_lines(calendar, MailListResult((), "granted"))
    lines.append(f"Meeting prep: {event.title!r} — {when} (source: calendar)")
    if event.location:
        loc = sanitize_document_text(event.location)
        if loc:
            lines.append(f"Where: {loc} (source: calendar)")
    if link := _calendar_text(event.url):
        lines.append(f"Meeting link: {link} (source: calendar)")
    if agenda := _calendar_text(event.notes):
        lines.append(f"Invite agenda (source: calendar): {_cap_words(agenda, limit=_AGENDA_WORD_LIMIT)}")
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


def _cap_words(text: str, *, limit: int = WORD_LIMIT) -> str:
    words = text.split()
    if len(words) <= limit:
        return text.strip()
    return " ".join(words[:limit]).rstrip() + "…"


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

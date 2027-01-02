"""macOS Reminders via EventKit (HEA-256). Separate from SQLite reminders tools."""

from __future__ import annotations

import contextvars
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from hearth_nb import connection_scopes
from hearth_nb.apple_reminders_idempotency import (
    AppleReminderWriteIdempotency,
    abandon_apple_reminder_approval,
    begin_apple_reminder_write,
    finish_apple_reminder_write,
)
from hearth_nb.flags import flag_env_value
from hearth_nb.reminders.routing import (
    user_message_requests_reminder_action,
    user_message_requests_reminder_create,
)

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_APPLE_REMINDERS_ENABLED"
_APPROVAL_TTL_SECONDS = 300
_ALLOWED_TEST_LIST = "Hearth Test"
_MSG_STORE_UNAVAILABLE = (
    "I can't open the approvals store right now, so I won't add Apple Reminders. Try again later."
)
_MSG_PERMISSION = (
    "Reminders access isn't granted yet. Open System Settings, go to Privacy & Security, "
    "then Reminders, and allow Hearth."
)
_MSG_UNAVAILABLE = (
    "I can't set reminders right now. Turn on Hearth reminders or Apple Reminders in settings."
)
_MSG_ASK_BACKEND = (
    "Do you want this in Hearth's reminders or the Apple Reminders app? "
    "Say which one and repeat the reminder."
)
_EK_REMINDER_ENTITY = 1
# EventKit uses 3 for both legacy Authorized and FullAccess.
_EK_FULL_ACCESS = 3
_LIST_FETCH_TIMEOUT_SECONDS = 5
_MSG_LIST_UNAVAILABLE = "I couldn't read Apple Reminders right now. Try again later."
_APPLE_NAMED = re.compile(
    r"\b(?:apple\s+reminders?|reminders?\s+app|macos\s+reminders?|in\s+apple)\b",
    re.I,
)
_HEARTH_NAMED = re.compile(r"\bhearth(?:'?s)?\s+reminders?\b", re.I)
_RECALL_REMIND_ME = re.compile(
    r"^\s*remind\s+me\s+(?:what|when|where|who|how|if)\b",
    re.IGNORECASE,
)
_LIST_TAIL = re.compile(r"\s+on\s+list\s+(.+)$", re.I)
_AT_TIME = re.compile(r"\s+at\s+(.+)$", re.I)
_NOW: contextvars.ContextVar[datetime | None] = contextvars.ContextVar("hearth_apple_reminder_now", default=None)


def nb_apple_reminders_enabled() -> bool:
    return flag_env_value(FLAG)


def set_apple_reminders_clock_for_tests(when: datetime | None) -> None:
    _NOW.set(when)


def _utc_now() -> datetime:
    fixed = _NOW.get()
    if fixed is not None:
        return fixed.astimezone(UTC)
    return datetime.now(UTC)


def _user_tz() -> ZoneInfo:
    from hearth_nb.reminders.runtime import default_user_timezone

    try:
        return ZoneInfo(default_user_timezone())
    except Exception:
        return ZoneInfo("America/Los_Angeles")


def mentions_apple_reminders(text: str) -> bool:
    return bool(_APPLE_NAMED.search(text or ""))


def classify_reminder_backend_route(text: str) -> str:
    """Return apple, hearth, ask, unavailable, or none."""
    if not user_message_requests_reminder_action(text):
        return "none"
    if nb_apple_reminders_enabled() and _RECALL_REMIND_ME.match((text or "").strip()):
        return "none"
    hearth = _hearth_reminders_on()
    apple = nb_apple_reminders_enabled()
    if not hearth and not apple:
        return "unavailable"
    # List/cancel/complete/update use hearth SQLite tools only (HEA-256 adds via EventKit).
    if not user_message_requests_reminder_create(text):
        return "hearth" if hearth else "unavailable"
    if hearth and apple:
        if mentions_apple_reminders(text):
            return "apple"
        if _HEARTH_NAMED.search(text):
            return "hearth"
        return "ask"
    if apple:
        return "apple"
    return "hearth"


def _hearth_reminders_on() -> bool:
    from hearth_nb.reminders.runtime import nb_reminders_enabled

    return nb_reminders_enabled()


def apple_reminders_listing_enabled() -> bool:
    return (
        connection_scopes.enabled()
        and nb_apple_reminders_enabled()
        and not _hearth_reminders_on()
    )


def list_open_apple_reminders() -> str:
    """Read open reminders after checking current Connections consent and macOS access."""
    if not apple_reminders_listing_enabled():
        return _MSG_LIST_UNAVAILABLE
    if not connection_scopes.reminders_connected():
        return connection_scopes.REMINDERS_MISSING
    if sys.platform != "darwin":
        return _MSG_LIST_UNAVAILABLE

    try:
        import EventKit  # type: ignore[import-not-found]

        event_store = EventKit.EKEventStore
        if event_store.authorizationStatusForEntityType_(_EK_REMINDER_ENTITY) != _EK_FULL_ACCESS:
            return _MSG_PERMISSION

        store = event_store.alloc().init()
        predicate = store.predicateForIncompleteRemindersWithDueDateStarting_ending_calendars_(
            None, None, None
        )
        finished = Event()
        reminders = None

        def receive(rows: Any) -> None:
            nonlocal reminders
            reminders = rows
            finished.set()

        request = store.fetchRemindersMatchingPredicate_completion_(predicate, receive)
        if not finished.wait(_LIST_FETCH_TIMEOUT_SECONDS):
            store.cancelFetchRequest_(request)
            return _MSG_LIST_UNAVAILABLE
        if reminders is None:
            return _MSG_LIST_UNAVAILABLE
        titles = [str(reminder.title() or "Untitled reminder") for reminder in reminders]
    except Exception:
        logger.warning("Apple Reminders listing failed")
        return _MSG_LIST_UNAVAILABLE

    if not titles:
        return "No open reminders in Apple Reminders."
    return "Open Apple Reminders:\n" + "\n".join(f"- {title}" for title in titles)


def apple_reminders_require_persisted_approvals() -> bool:
    return nb_apple_reminders_enabled()


def try_open_apple_reminders_approvals_store(data_dir: Path) -> Any | None:
    from hearth_nb.approvals_store import ApprovalsStore
    from hearth_nb.store.db import resolve_hearth_db_path

    try:
        return ApprovalsStore.open(db_path=resolve_hearth_db_path(data_dir))
    except Exception:
        return None


class AppleReminderClarify(Exception):
    def __init__(self, question: str) -> None:
        self.question = question
        super().__init__(question)


@dataclass(frozen=True)
class ResolvedAppleReminder:
    title: str
    due_at: datetime | None
    due_phrase: str
    list_name: str
    list_calendar_id: str


def _title_case_task(text: str) -> str:
    body = text.strip()
    if not body:
        return "Reminder"
    return body[0].upper() + body[1:] if body else body


def parse_remind_user_text(user_text: str) -> tuple[str, str, str | None]:
    """Return title fragment, time phrase, optional list phrase from a remind-me message."""
    text = (user_text or "").strip()
    low = text.lower()
    if not low.startswith("remind me"):
        raise AppleReminderClarify("Say something like: remind me to call mom at 6.")
    body = re.sub(r"^\s*remind\s+me\s+", "", text, flags=re.I).strip()
    body = re.sub(r"^\s*to\s+", "", body, flags=re.I).strip()
    body = re.sub(r"^\s*(?:in\s+)?apple\s+reminders\s+(?:to\s+)?", "", body, flags=re.I).strip()
    list_name: str | None = None
    m_list = _LIST_TAIL.search(body)
    if m_list:
        list_name = m_list.group(1).strip().strip("'\"")
        body = body[: m_list.start()].strip()
    time_phrase = ""
    m_at = _AT_TIME.search(body)
    if m_at:
        time_phrase = m_at.group(1).strip()
        body = body[: m_at.start()].strip()
    title = _title_case_task(body)
    return title, time_phrase, list_name


def _parse_hour_choice(phrase: str, tz: ZoneInfo) -> tuple[datetime, datetime] | None:
    """When both AM and PM today are still ahead, return the two candidates."""
    low = phrase.lower().strip()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", low)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    mer = m.group(3)
    if mer or hour > 12:
        return None
    if hour < 1 or hour > 12 or minute > 59:
        return None
    now_local = _utc_now().astimezone(tz)
    today = now_local.date()

    def at_mer(h: int, suffix: str) -> datetime:
        if suffix == "pm" and h != 12:
            h += 12
        if suffix == "am" and h == 12:
            h = 0
        return datetime(today.year, today.month, today.day, h, minute, tzinfo=tz)

    am_dt = at_mer(hour, "am")
    pm_dt = at_mer(hour, "pm")
    if am_dt > now_local and pm_dt > now_local:
        return am_dt, pm_dt
    return None


def _format_due_display(dt: datetime) -> str:
    hour = dt.strftime("%I").lstrip("0") or "12"
    zone = dt.tzname() or ""
    return f"{dt.strftime('%a %b')} {dt.day}, {dt.year} at {hour}:{dt:%M} {dt:%p} {zone}".strip()


def resolve_due_datetime(time_phrase: str, tz: ZoneInfo) -> tuple[datetime | None, str]:
    phrase = (time_phrase or "").strip()
    if not phrase:
        return None, "no due date"
    ambiguous = _parse_hour_choice(phrase, tz)
    if ambiguous is not None:
        am_dt, pm_dt = ambiguous
        raise AppleReminderClarify(
            f"Did you mean {_format_due_display(am_dt).split(' at ', 1)[-1]} or "
            f"{_format_due_display(pm_dt).split(' at ', 1)[-1]}?"
        )
    low = phrase.lower()
    m = re.match(
        r"^(?:on\s+)?(\d{4}-\d{2}-\d{2})?\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$",
        low,
    )
    if not m:
        raise AppleReminderClarify(f"I couldn't understand the time {phrase!r}.")
    date_s, hour_s, minute_s, mer = m.group(1), m.group(2), m.group(3), m.group(4)
    hour = int(hour_s)
    minute = int(minute_s or 0)
    now_local = _utc_now().astimezone(tz)
    if date_s:
        year, month, day = (int(x) for x in date_s.split("-"))
        base_date = datetime(year, month, day, tzinfo=tz).date()
    else:
        base_date = now_local.date()
    if mer:
        if mer == "pm" and hour != 12:
            hour += 12
        if mer == "am" and hour == 12:
            hour = 0
    elif 1 <= hour <= 12:
        candidates: list[datetime] = []
        for suffix in ("am", "pm"):
            h = hour
            if suffix == "pm" and h != 12:
                h += 12
            if suffix == "am" and h == 12:
                h = 0
            candidates.append(datetime(base_date.year, base_date.month, base_date.day, h, minute, tzinfo=tz))
        future = sorted(d for d in candidates if d > now_local)
        if future:
            chosen = future[0]
        else:
            tomorrow = base_date + timedelta(days=1)
            h = hour if hour != 12 else 0
            chosen = datetime(tomorrow.year, tomorrow.month, tomorrow.day, h, minute, tzinfo=tz)
        return chosen, _format_due_display(chosen)
    if hour > 23 or minute > 59:
        raise AppleReminderClarify(f"I couldn't understand the time {phrase!r}.")
    chosen = datetime(base_date.year, base_date.month, base_date.day, hour, minute, tzinfo=tz)
    if chosen <= now_local and not date_s:
        chosen += timedelta(days=1)
    return chosen, _format_due_display(chosen)


def format_confirm_summary(
    *,
    title: str,
    due_phrase: str,
    list_name: str,
    approval_id: str | None = None,
) -> str:
    when = f"for {due_phrase}" if due_phrase != "no due date" else "with no due date"
    yes = f"yes:{approval_id}" if approval_id else "yes"
    return (
        f"Add {title!r} {when}, list {list_name!r}? Reply {yes} or no."
    )


def enforce_list_write_guard(list_name: str) -> None:
    if (os.environ.get("HEARTH_NB_APPLE_REMINDERS_LIVE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return
    if list_name.strip() != _ALLOWED_TEST_LIST:
        raise AppleReminderClarify(
            f"For safety I only write to the {_ALLOWED_TEST_LIST!r} list in tests. "
            "Set HEARTH_NB_APPLE_REMINDERS_LIVE=1 on a Mac to use other lists."
        )


@dataclass(frozen=True)
class ReminderListRef:
    title: str
    calendar_id: str


@dataclass(frozen=True)
class DueDateComponentFields:
    year: int
    month: int
    day: int
    hour: int
    minute: int
    second: int


def due_at_to_component_fields(due_at: datetime, tz: ZoneInfo) -> DueDateComponentFields:
    local = due_at.astimezone(tz)
    return DueDateComponentFields(
        year=local.year,
        month=local.month,
        day=local.day,
        hour=local.hour,
        minute=local.minute,
        second=local.second,
    )


def build_ns_date_components_for_due_at(due_at: datetime, tz: ZoneInfo) -> object:
    """Build Foundation NSDateComponents for EventKit (macOS only)."""
    if sys.platform != "darwin":
        raise RuntimeError("NSDateComponents require macOS")
    from Foundation import NSDateComponents, NSTimeZone  # type: ignore[import-not-found]

    fields = due_at_to_component_fields(due_at, tz)
    comps = NSDateComponents.alloc().init()
    comps.setYear_(fields.year)
    comps.setMonth_(fields.month)
    comps.setDay_(fields.day)
    comps.setHour_(fields.hour)
    comps.setMinute_(fields.minute)
    comps.setSecond_(fields.second)
    comps.setTimeZone_(NSTimeZone.timeZoneWithName_(str(tz)))
    return comps


class AppleRemindersBackend(Protocol):
    def permission(self) -> str: ...
    def resolve_list(self, name: str | None) -> ReminderListRef | str: ...
    def write_reminder(
        self,
        *,
        title: str,
        list_id: str,
        due_at: datetime | None,
    ) -> str: ...


class FakeAppleRemindersBackend:
    def __init__(
        self,
        *,
        permission: str = "granted",
        lists: dict[str, str] | None = None,
    ) -> None:
        self._permission = permission
        self._lists = dict(lists or {_ALLOWED_TEST_LIST: "list-hearth-test", "Groceries": "list-g"})
        self.writes: list[dict[str, Any]] = []

    def permission(self) -> str:
        return self._permission

    def resolve_list(self, name: str | None) -> ReminderListRef | str:
        if self._permission != "granted":
            return _MSG_PERMISSION
        key = (name or "").strip()
        if not key:
            for default_name in ("Default", _ALLOWED_TEST_LIST):
                if default_name in self._lists:
                    key = default_name
                    break
            if not key and self._lists:
                key = next(iter(sorted(self._lists)))
        cid = self._lists.get(key)
        if cid is None:
            known = ", ".join(sorted(self._lists))
            return f"Which Reminders list? I know: {known}."
        return ReminderListRef(title=key, calendar_id=cid)

    def write_reminder(
        self,
        *,
        title: str,
        list_id: str,
        due_at: datetime | None,
    ) -> str:
        if self._permission != "granted":
            return _MSG_PERMISSION
        rid = f"ek-rem-{len(self.writes) + 1}"
        self.writes.append({"title": title, "list_id": list_id, "due_at": due_at, "id": rid})
        return rid


class EventKitAppleRemindersBackend:
    def permission(self) -> str:
        if sys.platform != "darwin":
            return "unavailable"
        try:
            import EventKit  # type: ignore[import-not-found]
        except ImportError:
            return "unavailable"
        status = int(EventKit.EKEventStore.authorizationStatusForEntityType_(_EK_REMINDER_ENTITY))
        if status in {3, 4}:
            return "granted"
        if status == 0:
            return "not_determined"
        return "denied"

    def resolve_list(self, name: str | None) -> ReminderListRef | str:
        state = self.permission()
        if state != "granted":
            return _MSG_PERMISSION
        try:
            import EventKit  # type: ignore[import-not-found]
        except ImportError:
            return "EventKit bindings missing (pyobjc-framework-EventKit, MIT)."
        store = EventKit.EKEventStore.alloc().init()
        calendars = store.calendarsForEntityType_(_EK_REMINDER_ENTITY) or []
        by_title = {str(c.title() or ""): str(c.calendarIdentifier() or "") for c in calendars}
        if not by_title:
            return "No Reminders lists are visible."
        want = (name or "").strip()
        if not want:
            default = store.defaultCalendarForNewReminders()
            if default is not None:
                title = str(default.title() or "").strip()
                if not title:
                    return "No default Reminders list title is visible."
                return ReminderListRef(
                    title=title,
                    calendar_id=str(default.calendarIdentifier() or ""),
                )
            want = next(iter(by_title))
        cid = by_title.get(want)
        if cid is None:
            known = ", ".join(sorted(by_title))
            return f"Which Reminders list? I know: {known}."
        return ReminderListRef(title=want, calendar_id=cid)

    def write_reminder(
        self,
        *,
        title: str,
        list_id: str,
        due_at: datetime | None,
    ) -> str:
        state = self.permission()
        if state != "granted":
            return _MSG_PERMISSION
        try:
            import EventKit  # type: ignore[import-not-found]
        except ImportError:
            return "EventKit bindings missing (pyobjc-framework-EventKit, MIT)."
        store = EventKit.EKEventStore.alloc().init()
        reminder = EventKit.EKReminder.reminderWithEventStore_(store)
        reminder.setTitle_(title)
        cal = store.calendarWithIdentifier_(list_id)
        if cal is None:
            return "That Reminders list is no longer available."
        reminder.setCalendar_(cal)
        if due_at is not None:
            comps = build_ns_date_components_for_due_at(due_at, _user_tz())
            reminder.setDueDateComponents_(comps)
        ok, err = store.saveReminder_commit_error_(reminder, True, None)
        if not ok:
            detail = str(err) if err is not None else "unknown error"
            logger.info("EventKit reminder save failed: %s", detail)
            return "I couldn't save that reminder to Apple Reminders."
        return str(reminder.calendarItemIdentifier() or "")


_TEST_BACKEND: AppleRemindersBackend | None = None


def set_apple_reminders_backend_for_tests(backend: AppleRemindersBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def _backend() -> AppleRemindersBackend:
    return _TEST_BACKEND or EventKitAppleRemindersBackend()


def prepare_apple_reminder_from_user_text(user_text: str) -> ResolvedAppleReminder | str:
    route = classify_reminder_backend_route(user_text)
    if route == "unavailable":
        return _MSG_UNAVAILABLE
    if route == "ask":
        return _MSG_ASK_BACKEND
    if route != "apple":
        return ""
    tz = _user_tz()
    try:
        title, time_phrase, list_hint = parse_remind_user_text(user_text)
        due_at, due_phrase = resolve_due_datetime(time_phrase, tz)
    except AppleReminderClarify as exc:
        return exc.question
    resolved = _backend().resolve_list(list_hint)
    if isinstance(resolved, str):
        return resolved
    try:
        enforce_list_write_guard(resolved.title)
    except AppleReminderClarify as exc:
        return exc.question
    return ResolvedAppleReminder(
        title=title,
        due_at=due_at,
        due_phrase=due_phrase,
        list_name=resolved.title,
        list_calendar_id=resolved.calendar_id,
    )


def build_tool_payload(resolved: ResolvedAppleReminder) -> dict[str, Any]:
    due_iso = (
        resolved.due_at.astimezone(UTC).replace(microsecond=0).isoformat()
        if resolved.due_at is not None
        else ""
    )
    return {
        "title": resolved.title,
        "due_at_iso": due_iso,
        "due_phrase": resolved.due_phrase,
        "list": resolved.list_name,
        "list_calendar_id": resolved.list_calendar_id,
    }


def execute_apple_reminders_add(payload: dict[str, Any], *, approval_id: str = "") -> str:
    aid = str(approval_id or payload.get("action_id") or "").strip()
    title = str(payload.get("title") or "").strip()
    list_id = str(payload.get("list_calendar_id") or "").strip()
    due_iso = str(payload.get("due_at_iso") or "").strip()
    due_at: datetime | None = None
    if due_iso:
        due_at = datetime.fromisoformat(due_iso.replace("Z", "+00:00"))
    now = _utc_now()
    if due_at is not None and now > due_at.astimezone(UTC):
        return "That reminder time has already passed, so I didn't add it."
    perm = _backend().permission()
    if perm != "granted":
        return _MSG_PERMISSION
    state, prior_id, prior_msg = begin_apple_reminder_write(aid)
    if state == AppleReminderWriteIdempotency.DUPLICATE and prior_msg:
        return prior_msg
    if state == AppleReminderWriteIdempotency.IN_FLIGHT:
        return "That action is already running."
    try:
        rid = _backend().write_reminder(title=title, list_id=list_id, due_at=due_at)
        if rid.startswith(
            ("I ", "EventKit", "That Reminders", "No Reminders", "Reminders access")
        ):
            abandon_apple_reminder_approval(aid)
            return rid
        msg = f"Added {title!r} to Apple Reminders list {payload.get('list')!r}."
        finish_apple_reminder_write(aid, reminder_id=rid, outcome_message=msg)
        return msg
    except Exception:
        abandon_apple_reminder_approval(aid)
        logger.exception("apple reminder write failed")
        return "I couldn't save that reminder to Apple Reminders."


"""Read-only Gmail and Google Calendar HTTP clients (GET only)."""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterator
from urllib.parse import quote

from hearth_nb.calendar_read import CalendarEvent
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.google.calendar_sanitize import wrap_untrusted_calendar_text
from hearth_nb.google.constants import google_calendar_api_base, google_gmail_api_base
from hearth_nb.google.http_client import GoogleReadOnlyClient
from hearth_nb.google.oauth_flow import access_token_or_reconnect_message, get_google_access_token
from hearth_nb.mail.sanitize import wrap_untrusted_email

logger = logging.getLogger(__name__)

_GMAIL_TOOL = "gmail_read_recent"
_CAL_TOOL = "google_calendar_read"
_MAX_BODY = 4000
_HTTP = GoogleReadOnlyClient()


@dataclass(frozen=True)
class GmailMessage:
    message_id: str
    sender: str
    subject: str
    date: str
    snippet: str
    body: str
    to: str = ""
    sent: bool = False  # by the user
    bulk: bool = False  # it has a List-Unsubscribe header
    unread: bool = False


class FakeGmailBackend:
    def __init__(self, messages: tuple[GmailMessage, ...] = ()) -> None:
        self._messages = messages

    def list_recent(self, *, limit: int = 10) -> tuple[GmailMessage, ...]:
        return self._messages[:limit]


class FakeGoogleCalendarBackend:
    def __init__(self, events: tuple[CalendarEvent, ...] = ()) -> None:
        self._events = events

    def list_events(self, *, start: datetime, end: datetime) -> tuple[CalendarEvent, ...]:
        hits = [e for e in self._events if e.start_local < end and e.end_local > start]
        return tuple(sorted(hits, key=lambda e: e.start_local))


_TEST_GMAIL: FakeGmailBackend | None = None
_TEST_CALENDAR: FakeGoogleCalendarBackend | None = None


def set_google_gmail_backend_for_tests(backend: FakeGmailBackend | None) -> None:
    global _TEST_GMAIL
    _TEST_GMAIL = backend


def set_google_calendar_backend_for_tests(backend: FakeGoogleCalendarBackend | None) -> None:
    global _TEST_CALENDAR
    _TEST_CALENDAR = backend


def reset_google_backends_for_tests() -> None:
    set_google_gmail_backend_for_tests(None)
    set_google_calendar_backend_for_tests(None)


def _auth_header() -> dict[str, str]:
    token = get_google_access_token()
    return {"Authorization": f"Bearer {token}"}


def list_gmail_recent(*, limit: int = 10, query: str = "") -> tuple[GmailMessage, ...] | str:
    """The newest inbox messages, or with a Gmail search ``query`` the newest matches in all mail, sent mail included."""
    maybe = access_token_or_reconnect_message()
    if maybe is None:
        return "Google client is not set up yet."
    if maybe.startswith("Your Google connection"):
        return maybe
    if _TEST_GMAIL is not None:
        return _TEST_GMAIL.list_recent(limit=limit)
    try:
        base = google_gmail_api_base()
        listing = _HTTP.get_json(
            f"{base}/users/me/messages?maxResults={int(limit)}" + (f"&q={quote(query, safe='')}" if query else "&labelIds=INBOX"),
            tool=_GMAIL_TOOL,
            headers=_auth_header(),
        )
        ids = [str(item["id"]) for item in listing.get("messages", []) if isinstance(item, dict)]
        out: list[GmailMessage] = []
        for mid in ids[:limit]:
            detail = _HTTP.get_json(
                f"{base}/users/me/messages/{quote(mid)}?format=full",
                tool=_GMAIL_TOOL,
                headers=_auth_header(),
            )
            headers = {
                str(h.get("name", "")).lower(): str(h.get("value", ""))
                for h in detail.get("payload", {}).get("headers", [])
                if isinstance(h, dict)
            }
            body = _extract_body(detail.get("payload", {}))
            subject = sanitize_document_text(headers.get("subject", "")) or "(no subject)"
            sender = sanitize_document_text(headers.get("from", "")) or "unknown"
            snippet = sanitize_document_text(str(detail.get("snippet", ""))) or ""
            out.append(
                GmailMessage(
                    mid,
                    sender,
                    subject,
                    headers.get("date", ""),
                    snippet,
                    wrap_untrusted_email(body[:_MAX_BODY]),
                    sanitize_document_text(headers.get("to", "")),
                    "SENT" in (detail.get("labelIds") or ()),
                    bool(headers.get("list-unsubscribe")),
                    "UNREAD" in (detail.get("labelIds") or ()),
                )
            )
        return tuple(out)
    except Exception as exc:
        from hearth_nb.google.http_client import GoogleApiHttpError

        if isinstance(exc, GoogleApiHttpError) and str(exc) == "reconnect":
            from hearth_nb.google.constants import RECONNECT_MSG

            return RECONNECT_MSG
        raise


def _extract_body(payload: dict[str, Any]) -> str:
    if not payload:
        return ""
    if payload.get("body", {}).get("data"):
        raw = payload["body"]["data"]
        pad = "=" * (-len(raw) % 4)
        try:
            return base64.urlsafe_b64decode(raw + pad).decode("utf-8", errors="replace")
        except Exception:
            return ""
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            text = _extract_body(part)
            if text:
                return text
    return ""


def _fence_calendar_field(value: str | None) -> str | None:
    if not value:
        return None
    wrapped = wrap_untrusted_calendar_text(value)
    return wrapped or None


def list_google_calendar_events(
    *, start: datetime, end: datetime, busy_only: bool = False, require_connection: bool = False, text: str = "",
) -> tuple[CalendarEvent, ...] | str:
    """Events in the range. With ``text``, every event Google finds for it, and who was invited."""
    maybe = access_token_or_reconnect_message()
    if maybe is None:
        return "Google client is not set up yet." if busy_only or require_connection else ()
    if maybe.startswith("Your Google connection"):
        return maybe
    if _TEST_CALENDAR is not None:
        return _TEST_CALENDAR.list_events(start=start, end=end)
    try:
        base = google_calendar_api_base()
        params = (
            f"timeMin={quote(start.isoformat())}&timeMax={quote(end.isoformat())}"
            "&singleEvents=true&orderBy=startTime"
        ) + (f"&q={quote(text, safe='')}" if text else "")
        events: list[CalendarEvent] = []
        for item in _calendar_items(f"{base}/calendars/primary/events?{params}", all_pages=busy_only or bool(text)):
            if not isinstance(item, dict):
                continue
            if busy_only and (item.get("transparency") == "transparent" or item.get("status") == "cancelled"):
                continue
            title_raw = str(item.get("summary") or "(No title)")
            title = _fence_calendar_field(title_raw) or "(No title)"
            start_raw = item.get("start", {})
            end_raw = item.get("end", {})
            st = _parse_api_time(start_raw, tz=start.tzinfo)
            en = _parse_api_time(end_raw, tz=end.tzinfo, fallback=None if busy_only else st)
            if st is None or en is None:
                if busy_only:
                    return "I couldn't verify all Google Calendar event times."
                continue
            loc = _fence_calendar_field(str(item.get("location") or ""))
            notes = _fence_calendar_field(str(item.get("description") or ""))
            events.append(
                CalendarEvent(
                    title, st, en, loc, notes=notes, all_day=bool(start_raw.get("date")),
                    declined=any(isinstance(a, dict) and a.get("self") and a.get("responseStatus") == "declined"
                                 for a in item.get("attendees") or ()),
                    attendees=tuple(
                        sanitize_document_text(str(a[key])) for a in (item.get("organizer"), *(item.get("attendees") or ()))
                        if isinstance(a, dict) and not a.get("self") for key in ("displayName", "email") if a.get(key)
                    ) if text else (),
                )
            )
        return tuple(sorted(events, key=lambda e: e.start_local))
    except Exception as exc:
        from hearth_nb.google.http_client import GoogleApiHttpError

        if isinstance(exc, GoogleApiHttpError) and str(exc) == "reconnect":
            from hearth_nb.google.constants import RECONNECT_MSG

            return RECONNECT_MSG
        raise


def _calendar_items(url: str, *, all_pages: bool) -> Iterator[dict[str, Any]]:
    headers = _auth_header()
    page = url
    while True:
        payload = _HTTP.get_json(page, tool=_CAL_TOOL, headers=headers)
        yield from payload.get("items") or []
        token = payload.get("nextPageToken")
        if not all_pages or not token:
            return
        page = f"{url}&pageToken={quote(token, safe='')}"


def _parse_api_time(block: dict[str, Any], *, tz, fallback: datetime | None = None) -> datetime | None:
    if not isinstance(block, dict):
        return fallback
    if block.get("dateTime"):
        try:
            return datetime.fromisoformat(str(block["dateTime"]).replace("Z", "+00:00")).astimezone(tz)
        except ValueError:
            return fallback
    if block.get("date"):
        try:
            d = datetime.fromisoformat(str(block["date"]))
            return datetime(d.year, d.month, d.day, tzinfo=tz)
        except ValueError:
            return fallback
    return fallback

"""Hermetic Google OAuth/Gmail/Calendar fixtures (HEA-258)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from hearth_nb.google.api import (
    FakeGmailBackend,
    FakeGoogleCalendarBackend,
    GmailMessage,
    reset_google_backends_for_tests,
    set_google_calendar_backend_for_tests,
    set_google_gmail_backend_for_tests,
)
from hearth_nb.google.client_config import store_client_config_json
from hearth_nb.google.models import GoogleOAuthToken
from hearth_nb.google.oauth_storage import KeychainGoogleTokenStorage
from hearth_nb.google.scopes import GOOGLE_OAUTH_SCOPE_PARAM, REQUESTED_SCOPES
from hearth_nb.keychain import memory_keychain_backend, set_backend_for_tests

_LOCAL: "_GoogleMockServer | None" = None


class _GoogleMockServer:
    def __init__(self, base: str, httpd: ThreadingHTTPServer) -> None:
        self.base = base.rstrip("/")
        self._httpd = httpd

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _event_times(item: Mapping[str, Any]) -> tuple["datetime", "datetime"]:
    """Start and end for a fixture event.

    Fixed ``start``/``end`` ISO strings are used as given. Otherwise the event is
    placed ``day_offset`` days from today (default 1, "tomorrow") at ``hour`` in
    the user's time zone, so "what's on tomorrow?" cases don't expire.
    """
    from datetime import datetime, time as dt_time, timedelta
    from zoneinfo import ZoneInfo

    if item.get("start") and item.get("end"):
        return datetime.fromisoformat(str(item["start"])), datetime.fromisoformat(str(item["end"]))
    from hearth_nb.reminders.runtime import default_user_timezone

    tz = ZoneInfo(default_user_timezone())
    day = (datetime.now(tz) + timedelta(days=int(item.get("day_offset", 1)))).date()
    start = datetime.combine(day, dt_time(int(item.get("hour", 13))), tzinfo=tz)
    return start, start + timedelta(hours=int(item.get("duration_hours", 1)))


def _start_mock(meta: Mapping[str, Any]) -> _GoogleMockServer:
    oauth = meta.get("google_eval_oauth") or {}
    gmail_messages = meta.get("google_eval_gmail_messages") or []
    cal_events = meta.get("google_eval_calendar_events") or []
    rows: list[GmailMessage] = []
    for item in gmail_messages:
        if not isinstance(item, dict):
            continue
        body = str(item.get("body") or item.get("snippet") or "")
        rows.append(
            GmailMessage(
                str(item.get("message_id") or "g1"),
                str(item.get("sender") or "a@example.com"),
                str(item.get("subject") or "Hello"),
                str(item.get("date") or "2026-12-10T12:00:00+00:00"),
                str(item.get("snippet") or body[:120]),
                body,
            )
        )
    set_google_gmail_backend_for_tests(FakeGmailBackend(tuple(rows)))

    from datetime import datetime

    from hearth_nb.calendar_read import CalendarEvent
    from hearth_nb.google.calendar_sanitize import wrap_untrusted_calendar_text

    events: list[CalendarEvent] = []
    for item in cal_events:
        if not isinstance(item, dict):
            continue
        st, en = _event_times(item)
        title = str(item.get("title") or "Event")
        loc_raw = str(item.get("location") or "") or None
        notes_raw = str(item.get("description") or item.get("notes") or "") or None
        loc = wrap_untrusted_calendar_text(loc_raw) if loc_raw else None
        notes = wrap_untrusted_calendar_text(notes_raw) if notes_raw else None
        events.append(CalendarEvent(title, st, en, loc, notes=notes))
    set_google_calendar_backend_for_tests(FakeGoogleCalendarBackend(tuple(events)))

    scope_value = str(oauth.get("scope") or GOOGLE_OAUTH_SCOPE_PARAM)
    token_body = json.dumps(
        {
            "access_token": str(oauth.get("access_token") or "ya29.synthetic-eval-access-token"),
            "refresh_token": str(oauth.get("refresh_token") or "1//synthetic-eval-refresh-token-value"),
            "expires_in": int(oauth.get("expires_in") or 3600),
            "token_type": "Bearer",
            "scope": scope_value,
        }
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:
            return

        def _read(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path.endswith("/token"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(token_body)))
                self.end_headers()
                self.wfile.write(token_body)
                return
            if path.endswith("/revoke"):
                self.send_response(200)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    os.environ["HEARTH_GOOGLE_OAUTH_TOKEN_URL"] = f"{base}/token"
    os.environ["HEARTH_GOOGLE_OAUTH_REVOKE_URL"] = f"{base}/revoke"
    os.environ["HEARTH_GOOGLE_OAUTH_AUTHORIZE_URL"] = f"{base}/authorize"
    return _GoogleMockServer(base, httpd)


def apply_google_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    global _LOCAL
    if not meta:
        return False
    if not meta.get("google_eval"):
        return False
    set_backend_for_tests(memory_keychain_backend())
    client = meta.get("google_eval_client_json")
    if isinstance(client, str) and client.strip():
        store_client_config_json(client)
    elif isinstance(client, dict):
        store_client_config_json(json.dumps(client))
    connect = meta.get("google_eval_connect")
    if isinstance(connect, dict):
        cb = str(connect.get("callback_url") or "")
        os.environ["HEARTH_GOOGLE_EVAL_CONNECT_CALLBACK"] = cb
        os.environ["HEARTH_GOOGLE_EVAL_CODE_VERIFIER"] = str(connect.get("code_verifier") or "verifier")
        os.environ["HEARTH_GOOGLE_EVAL_OAUTH_STATE"] = str(connect.get("state") or "state")
        if cb:
            parsed = urlparse(cb)
            path = parsed.path or "/"
            redirect = f"{parsed.scheme}://{parsed.netloc}{path}"
            os.environ["HEARTH_GOOGLE_EVAL_CONNECT_REDIRECT_URI"] = redirect
    revoked = meta.get("google_eval_revoked")
    if revoked:
        os.environ["HEARTH_GOOGLE_EVAL_REVOKED"] = "1"
    stored = meta.get("google_eval_stored_token")
    if isinstance(stored, dict):
        KeychainGoogleTokenStorage().save(
            GoogleOAuthToken(
                access=str(stored.get("access") or "ya29.synthetic-stored-access"),
                refresh=str(stored.get("refresh") or "1//synthetic-stored-refresh-token-abc"),
                expires=int(stored.get("expires") or 1),
                scopes=REQUESTED_SCOPES,
            )
        )
    _LOCAL = _start_mock(meta)
    return True


def clear_google_eval_fixture() -> None:
    global _LOCAL
    reset_google_backends_for_tests()
    set_backend_for_tests(None)
    for key in (
        "HEARTH_GOOGLE_OAUTH_TOKEN_URL",
        "HEARTH_GOOGLE_OAUTH_REVOKE_URL",
        "HEARTH_GOOGLE_OAUTH_AUTHORIZE_URL",
        "HEARTH_GOOGLE_EVAL_CONNECT_CALLBACK",
        "HEARTH_GOOGLE_EVAL_CONNECT_REDIRECT_URI",
        "HEARTH_GOOGLE_EVAL_CODE_VERIFIER",
        "HEARTH_GOOGLE_EVAL_OAUTH_STATE",
        "HEARTH_GOOGLE_EVAL_REVOKED",
    ):
        os.environ.pop(key, None)
    if _LOCAL is not None:
        _LOCAL.shutdown()
        _LOCAL = None
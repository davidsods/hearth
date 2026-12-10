"""Google OAuth and API endpoints (overridable in hermetic tests)."""

from __future__ import annotations

import os

from hearth_nb.google.scopes import GOOGLE_OAUTH_SCOPE_PARAM

GOOGLE_OAUTH_SCOPES = GOOGLE_OAUTH_SCOPE_PARAM

_OAUTH_ACCOUNT = "default"
_CLIENT_ACCOUNT = "desktop"
_KEYCHAIN_OAUTH_JSON_ACCOUNT = _OAUTH_ACCOUNT


def _env(name: str, default: str) -> str:
    raw = (os.environ.get(name) or "").strip()
    return raw or default


def google_authorize_url() -> str:
    return _env("HEARTH_GOOGLE_OAUTH_AUTHORIZE_URL", "https://accounts.google.com/o/oauth2/v2/auth")


def google_token_url() -> str:
    return _env("HEARTH_GOOGLE_OAUTH_TOKEN_URL", "https://oauth2.googleapis.com/token")


def google_revoke_url() -> str:
    return _env("HEARTH_GOOGLE_OAUTH_REVOKE_URL", "https://oauth2.googleapis.com/revoke")


def google_gmail_api_base() -> str:
    return _env("HEARTH_GOOGLE_GMAIL_API_BASE", "https://gmail.googleapis.com/gmail/v1").rstrip("/")


def google_calendar_api_base() -> str:
    return _env(
        "HEARTH_GOOGLE_CALENDAR_API_BASE",
        "https://www.googleapis.com/calendar/v3",
    ).rstrip("/")


RECONNECT_MSG = (
    'Your Google connection expired or was revoked. Say "connect Google" to sign in again.'
)

SETUP_STEPS = (
    "To connect Gmail and Google Calendar read-only:\n"
    "1. In Google Cloud Console, create a Desktop OAuth client in Personal "
    "(production) mode — not Testing (Testing refresh tokens expire after 7 days).\n"
    "2. Enable Gmail API and Google Calendar API for that project.\n"
    "3. Download the client JSON and import it into Hearth (stored in the Mac keychain only).\n"
    '4. Say "connect Google" again — consent opens in your browser; Hearth uses a local loopback callback.\n'
    "Scopes requested: read-only Gmail and Calendar events only."
)
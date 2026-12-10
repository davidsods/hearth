"""Requested Google OAuth scopes (HEA-258 architecture review)."""

from __future__ import annotations

GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
CALENDAR_EVENTS_READONLY = "https://www.googleapis.com/auth/calendar.events.readonly"

REQUESTED_SCOPES: frozenset[str] = frozenset({GMAIL_READONLY, CALENDAR_EVENTS_READONLY})
GOOGLE_OAUTH_SCOPE_PARAM = " ".join(sorted(REQUESTED_SCOPES))

SCOPE_MISMATCH_MSG = (
    "Google returned unexpected permissions. The token was not saved. "
    'Try "connect Google" again and approve only read-only Gmail and Calendar.'
)


def normalize_granted_scopes(raw: object) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        return frozenset(part for part in raw.split() if part)
    if isinstance(raw, list):
        return frozenset(str(part) for part in raw if str(part).strip())
    return frozenset()


def scopes_match_requested(granted: frozenset[str]) -> bool:
    return granted == REQUESTED_SCOPES
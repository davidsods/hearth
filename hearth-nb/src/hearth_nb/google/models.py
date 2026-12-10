"""Google OAuth token model (stdlib only)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class GoogleOAuthToken:
    access: str
    refresh: str
    expires: int
    scopes: frozenset[str]
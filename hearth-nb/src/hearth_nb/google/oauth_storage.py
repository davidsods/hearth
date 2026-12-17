"""Keychain-backed OAuth token storage."""

from __future__ import annotations

import json
import time

from hearth_nb.google.constants import _KEYCHAIN_OAUTH_JSON_ACCOUNT
from hearth_nb.google.models import GoogleOAuthToken
from hearth_nb.google.scopes import REQUESTED_SCOPES
from hearth_nb.keychain import GOOGLE_OAUTH_SERVICE, delete_secret, get_secret, set_secret
from hearth_nb.secret_redaction import unregister_exact_secret
from hearth_nb import tracing as trace_redaction


class KeychainGoogleTokenStorage:
    """Persist OAuth tokens in hearth keychain only."""

    def load(self) -> GoogleOAuthToken | None:
        raw = get_secret(GOOGLE_OAUTH_SERVICE, _KEYCHAIN_OAUTH_JSON_ACCOUNT)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            scopes_raw = data.get("scopes")
            scopes = (
                frozenset(str(s) for s in scopes_raw)
                if isinstance(scopes_raw, list)
                else REQUESTED_SCOPES
            )
            token = GoogleOAuthToken(
                access=str(data["access"]),
                refresh=str(data["refresh"]),
                expires=int(data["expires"]),
                scopes=scopes,
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        trace_redaction.register_live_secret_redaction(token.access)
        trace_redaction.register_live_secret_redaction(token.refresh)
        return token

    def save(self, token: GoogleOAuthToken) -> None:
        unregister_exact_secret(token.access)
        unregister_exact_secret(token.refresh)
        payload = {
            "access": token.access,
            "refresh": token.refresh,
            "expires": int(token.expires),
            "scopes": sorted(token.scopes),
        }
        set_secret(
            GOOGLE_OAUTH_SERVICE,
            _KEYCHAIN_OAUTH_JSON_ACCOUNT,
            json.dumps(payload, ensure_ascii=True),
        )
        trace_redaction.register_live_secret_redaction(token.access)
        trace_redaction.register_live_secret_redaction(token.refresh)

    def clear(self) -> None:
        existing = self.load()
        if existing:
            unregister_exact_secret(existing.access)
            unregister_exact_secret(existing.refresh)
        delete_secret(GOOGLE_OAUTH_SERVICE, _KEYCHAIN_OAUTH_JSON_ACCOUNT)


def token_is_fresh(token: GoogleOAuthToken, *, min_ttl_seconds: int = 60) -> bool:
    now_ms = int(time.time() * 1000)
    return token.expires - now_ms > min_ttl_seconds * 1000
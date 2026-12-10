"""Keychain-backed OAuth token storage (oauth-cli-kit TokenStorage protocol)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from oauth_cli_kit.models import OAuthToken

from hearth_nb.google.constants import _KEYCHAIN_OAUTH_JSON_ACCOUNT
from hearth_nb.keychain import GOOGLE_OAUTH_SERVICE, delete_secret, get_secret, set_secret
from hearth_nb.secret_redaction import register_exact_secret, unregister_exact_secret


def _token_path() -> Path:
    import os

    base = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return base / "nb" / "google-oauth.lock"


class KeychainGoogleTokenStorage:
    """Persist OAuthToken JSON in hearth keychain only."""

    def get_token_path(self) -> Path:
        return _token_path()

    def load(self) -> OAuthToken | None:
        raw = get_secret(GOOGLE_OAUTH_SERVICE, _KEYCHAIN_OAUTH_JSON_ACCOUNT)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            token = OAuthToken(
                access=str(data["access"]),
                refresh=str(data["refresh"]),
                expires=int(data["expires"]),
                account_id=data.get("account_id"),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        register_exact_secret(token.access)
        register_exact_secret(token.refresh)
        return token

    def save(self, token: OAuthToken) -> None:
        unregister_exact_secret(token.access)
        unregister_exact_secret(token.refresh)
        payload = {
            "access": token.access,
            "refresh": token.refresh,
            "expires": int(token.expires),
        }
        if token.account_id:
            payload["account_id"] = token.account_id
        set_secret(
            GOOGLE_OAUTH_SERVICE,
            _KEYCHAIN_OAUTH_JSON_ACCOUNT,
            json.dumps(payload, ensure_ascii=True),
        )
        register_exact_secret(token.access)
        register_exact_secret(token.refresh)

    def clear(self) -> None:
        existing = self.load()
        if existing:
            unregister_exact_secret(existing.access)
            unregister_exact_secret(existing.refresh)
        delete_secret(GOOGLE_OAUTH_SERVICE, _KEYCHAIN_OAUTH_JSON_ACCOUNT)


def token_is_fresh(token: OAuthToken, *, min_ttl_seconds: int = 60) -> bool:
    now_ms = int(time.time() * 1000)
    return token.expires - now_ms > min_ttl_seconds * 1000
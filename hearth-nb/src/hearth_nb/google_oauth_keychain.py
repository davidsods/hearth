"""Google OAuth secrets via ``hearth_nb.keychain`` only (HEA-260).

No ``.env``, file, vault, or ``security`` CLI fallbacks. Telegram and Tavily keep
their legacy token sources; wire Google connect through this module.
"""

from __future__ import annotations

from hearth_nb.keychain import (
    GOOGLE_CLIENT_SERVICE,
    GOOGLE_OAUTH_SERVICE,
    delete_secret,
    get_secret,
    set_secret,
)

REFRESH_ACCOUNT = "refresh"
CLIENT_ID_ACCOUNT = "client-id"
CLIENT_SECRET_ACCOUNT = "client-secret"


def get_oauth_refresh_token() -> str | None:
    return get_secret(GOOGLE_OAUTH_SERVICE, REFRESH_ACCOUNT)


def set_oauth_refresh_token(value: str) -> None:
    set_secret(GOOGLE_OAUTH_SERVICE, REFRESH_ACCOUNT, value)


def delete_oauth_refresh_token() -> bool:
    return delete_secret(GOOGLE_OAUTH_SERVICE, REFRESH_ACCOUNT)


def get_oauth_client_id() -> str | None:
    return get_secret(GOOGLE_CLIENT_SERVICE, CLIENT_ID_ACCOUNT)


def set_oauth_client_id(value: str) -> None:
    set_secret(GOOGLE_CLIENT_SERVICE, CLIENT_ID_ACCOUNT, value)


def get_oauth_client_secret() -> str | None:
    return get_secret(GOOGLE_CLIENT_SERVICE, CLIENT_SECRET_ACCOUNT)


def set_oauth_client_secret(value: str) -> None:
    set_secret(GOOGLE_CLIENT_SERVICE, CLIENT_SECRET_ACCOUNT, value)
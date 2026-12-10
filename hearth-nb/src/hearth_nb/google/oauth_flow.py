"""Google OAuth connect, refresh, revoke (oauth-cli-kit PKCE + keychain)."""

from __future__ import annotations

import asyncio
import logging
import urllib.parse
import webbrowser
from typing import Callable

import httpx
from oauth_cli_kit.flow import _refresh_token
from oauth_cli_kit.models import OAuthProviderConfig, OAuthToken
from oauth_cli_kit.pkce import _create_state, _generate_pkce, _parse_authorization_input
from oauth_cli_kit.server import _start_local_server

from hearth_nb.egress_hosts import GOOGLE_CONNECT_HOSTS  # noqa: F401 — re-export for tests
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.google.client_config import GoogleClientConfig, load_client_config
from hearth_nb.google.constants import (
    GOOGLE_OAUTH_SCOPES,
    RECONNECT_MSG,
    google_authorize_url,
    google_revoke_url,
    google_token_url,
)
from hearth_nb.google.oauth_storage import KeychainGoogleTokenStorage, token_is_fresh

logger = logging.getLogger(__name__)

_OAUTH_TOOL = "google_oauth"
_STORAGE = KeychainGoogleTokenStorage()


def _provider(client: GoogleClientConfig, redirect_uri: str) -> OAuthProviderConfig:
    return OAuthProviderConfig(
        client_id=client.client_id,
        authorize_url=google_authorize_url(),
        token_url=google_token_url(),
        redirect_uri=redirect_uri,
        scope=GOOGLE_OAUTH_SCOPES,
        token_filename="hearth-google.json",
    )


def is_google_connected() -> bool:
    return _STORAGE.load() is not None


def disconnect_google() -> str:
    token = _STORAGE.load()
    if token is None:
        return "Google is not connected."
    with user_egress_tool(_OAUTH_TOOL, declared_hosts=GOOGLE_CONNECT_HOSTS):
        try:
            with httpx.Client(timeout=30.0) as client:
                client.post(
                    google_revoke_url(),
                    data={"token": token.refresh},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
        except httpx.HTTPError:
            logger.debug("google revoke failed", exc_info=True)
    _STORAGE.clear()
    return "Google read-only access is off. Say \"connect Google\" to sign in again."


def get_google_access_token(*, min_ttl_seconds: int = 60) -> str:
    import os

    if (os.environ.get("HEARTH_GOOGLE_EVAL_REVOKED") or "").strip() == "1":
        raise RuntimeError("reconnect")
    client = load_client_config()
    if client is None:
        raise RuntimeError("missing_client")
    token = _STORAGE.load()
    if token is None:
        raise RuntimeError("not_connected")
    if token_is_fresh(token, min_ttl_seconds=min_ttl_seconds):
        return token.access
    with user_egress_tool(_OAUTH_TOOL, declared_hosts=GOOGLE_CONNECT_HOSTS):
        try:
            refreshed = _refresh_token(token.refresh, _provider(client, "http://127.0.0.1"))
            _STORAGE.save(refreshed)
            return refreshed.access
        except Exception as exc:
            logger.info("google token refresh failed: %s", type(exc).__name__)
            raise RuntimeError("reconnect") from exc


def access_token_or_reconnect_message() -> str | None:
    """Return access token, or a user-visible reconnect string, or None if no client."""
    try:
        return get_google_access_token()
    except RuntimeError as exc:
        if str(exc) == "missing_client":
            return None
        if str(exc) in {"not_connected", "reconnect"}:
            return RECONNECT_MSG
        raise


def _exchange_code_sync(
    code: str,
    verifier: str,
    client: GoogleClientConfig,
    redirect_uri: str,
) -> OAuthToken:
    import time

    from oauth_cli_kit.pkce import _parse_token_payload

    data = {
        "grant_type": "authorization_code",
        "client_id": client.client_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
    }
    with user_egress_tool(_OAUTH_TOOL, declared_hosts=GOOGLE_CONNECT_HOSTS):
        with httpx.Client(timeout=30.0) as http:
            response = http.post(
                google_token_url(),
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    if response.status_code != 200:
        raise RuntimeError(f"token_exchange_failed:{response.status_code}")
    payload = response.json()
    access, refresh, expires_in = _parse_token_payload(payload, "token response missing fields")
    return OAuthToken(
        access=access,
        refresh=refresh,
        expires=int(time.time() * 1000 + expires_in * 1000),
        account_id=None,
    )


def complete_connect_from_callback(
    callback: str,
    *,
    verifier: str,
    state: str,
    redirect_uri: str,
    client: GoogleClientConfig | None = None,
) -> OAuthToken:
    cfg = client or load_client_config()
    if cfg is None:
        raise RuntimeError("missing_client")
    parsed_code, parsed_state = _parse_authorization_input(callback)
    if not parsed_code:
        raise RuntimeError("missing_code")
    if parsed_state and parsed_state != state:
        raise RuntimeError("state_mismatch")
    token = _exchange_code_sync(parsed_code, verifier, cfg, redirect_uri)
    _STORAGE.save(token)
    return token


def connect_google_interactive(
    *,
    print_fn: Callable[[str], None] | None = None,
    open_browser: bool = True,
) -> str:
    client = load_client_config()
    if client is None:
        from hearth_nb.google.constants import SETUP_STEPS

        return SETUP_STEPS
    if print_fn is None:
        print_fn = lambda msg: None  # noqa: E731

    verifier, challenge = _generate_pkce()
    state = _create_state()
    redirect_uri = "http://127.0.0.1:1455/auth/callback"
    params = {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "scope": GOOGLE_OAUTH_SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
    }
    url = f"{google_authorize_url()}?{urllib.parse.urlencode(params)}"

    code_future: asyncio.Future[str] = asyncio.get_event_loop().create_future()

    def _on_code(code_value: str) -> None:
        if not code_future.done():
            code_future.set_result(code_value)

    server, server_error = _start_local_server(state, on_code=_on_code)
    if server_error:
        print_fn(
            "Could not start the local callback server. Paste the full redirect URL after you approve in the browser."
        )
    print_fn("Open this URL in your browser to connect Google (read-only):")
    print_fn(url)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    code: str | None = None
    try:
        if server and open_browser:
            try:
                code = asyncio.get_event_loop().run_until_complete(
                    asyncio.wait_for(code_future, timeout=120)
                )
            except asyncio.TimeoutError:
                server.shutdown()
                server.server_close()
                server = None
        if not code:
            raw = input("Paste the callback URL or authorization code: ").strip()
            parsed_code, parsed_state = _parse_authorization_input(raw)
            if parsed_state and parsed_state != state:
                return "Connect failed: state did not match."
            code = parsed_code
        if not code:
            return "Connect failed: no authorization code."
        token = _exchange_code_sync(code, verifier, client, redirect_uri)
        _STORAGE.save(token)
        return "Google is connected (read-only Gmail and Calendar)."
    except Exception:
        logger.exception("google connect failed")
        return "Connect failed. Check the client JSON and try again."
    finally:
        if server:
            server.shutdown()
            server.server_close()


"""Google OAuth connect, refresh, revoke (PKCE loopback + keychain)."""

from __future__ import annotations

import logging
import time
import urllib.parse
import webbrowser
from typing import Callable

import httpx

from hearth_nb.egress_hosts import GOOGLE_OAUTH_EGRESS_HOSTS
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.google.client_config import GoogleClientConfig, load_client_config
from hearth_nb.google.constants import (
    RECONNECT_MSG,
    SETUP_STEPS,
    google_authorize_url,
    google_revoke_url,
    google_token_url,
)
from hearth_nb.google.loopback_server import LoopbackOAuthError, run_loopback_server
from hearth_nb.google.models import GoogleOAuthToken
from hearth_nb.google.pkce import (
    generate_oauth_state,
    generate_pkce_pair,
    parse_authorization_input,
    state_matches,
)
from hearth_nb.google.scopes import (
    GOOGLE_OAUTH_SCOPE_PARAM,
    REQUESTED_SCOPES,
    SCOPE_MISMATCH_MSG,
    normalize_granted_scopes,
    scopes_match_requested,
)
from hearth_nb.google.oauth_storage import KeychainGoogleTokenStorage, token_is_fresh

logger = logging.getLogger(__name__)

_OAUTH_TOOL = "google_oauth"
_STORAGE = KeychainGoogleTokenStorage()


def is_google_connected() -> bool:
    return _STORAGE.load() is not None


def _token_from_payload(payload: dict, *, prior_refresh: str | None = None) -> GoogleOAuthToken:
    granted = normalize_granted_scopes(payload.get("scope"))
    if not scopes_match_requested(granted):
        raise RuntimeError("scope_mismatch")
    access = payload.get("access_token")
    refresh = payload.get("refresh_token") or prior_refresh
    expires_in = payload.get("expires_in")
    if not access or not refresh or not isinstance(expires_in, int):
        raise RuntimeError("token_response_incomplete")
    return GoogleOAuthToken(
        access=str(access),
        refresh=str(refresh),
        expires=int(time.time() * 1000 + expires_in * 1000),
        scopes=REQUESTED_SCOPES,
    )


def _post_token_endpoint(data: dict[str, str]) -> dict:
    with user_egress_tool(_OAUTH_TOOL, declared_hosts=GOOGLE_OAUTH_EGRESS_HOSTS):
        with httpx.Client(timeout=30.0) as http:
            response = http.post(
                google_token_url(),
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    if response.status_code != 200:
        raise RuntimeError(f"token_http_{response.status_code}")
    body = response.json()
    if not isinstance(body, dict):
        raise RuntimeError("token_bad_json")
    return body


def disconnect_google() -> str:
    token = _STORAGE.load()
    if token is None:
        return "Google is not connected."
    with user_egress_tool(_OAUTH_TOOL, declared_hosts=GOOGLE_OAUTH_EGRESS_HOSTS):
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
    try:
        payload = _post_token_endpoint(
            {
                "grant_type": "refresh_token",
                "refresh_token": token.refresh,
                "client_id": client.client_id,
            }
        )
        refreshed = _token_from_payload(payload, prior_refresh=token.refresh)
        _STORAGE.save(refreshed)
        return refreshed.access
    except RuntimeError as exc:
        if str(exc) == "scope_mismatch":
            _STORAGE.clear()
            raise RuntimeError("reconnect") from exc
        logger.info("google token refresh failed: %s", exc)
        raise RuntimeError("reconnect") from exc


def access_token_or_reconnect_message() -> str | None:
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
) -> GoogleOAuthToken:
    payload = _post_token_endpoint(
        {
            "grant_type": "authorization_code",
            "client_id": client.client_id,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        }
    )
    return _token_from_payload(payload)


def complete_connect_from_callback(
    callback: str,
    *,
    verifier: str,
    state: str,
    redirect_uri: str,
    client: GoogleClientConfig | None = None,
) -> GoogleOAuthToken:
    cfg = client or load_client_config()
    if cfg is None:
        raise RuntimeError("missing_client")
    parsed_code, parsed_state = parse_authorization_input(callback)
    if not parsed_code:
        raise RuntimeError("missing_code")
    if not state_matches(state, parsed_state):
        raise RuntimeError("state_mismatch")
    try:
        return _exchange_code_sync(parsed_code, verifier, cfg, redirect_uri)
    except RuntimeError as exc:
        if str(exc) == "scope_mismatch":
            _STORAGE.clear()
            raise
        raise


def save_token_after_validation(token: GoogleOAuthToken) -> None:
    if not scopes_match_requested(token.scopes):
        _STORAGE.clear()
        raise RuntimeError("scope_mismatch")
    _STORAGE.save(token)


def connect_scope_mismatch_message() -> str:
    _STORAGE.clear()
    return SCOPE_MISMATCH_MSG


def connect_google_interactive(
    *,
    print_fn: Callable[[str], None] | None = None,
    open_browser: bool = True,
) -> str:
    client = load_client_config()
    if client is None:
        return SETUP_STEPS
    if print_fn is None:
        print_fn = lambda msg: None  # noqa: E731

    verifier, challenge = generate_pkce_pair()
    state = generate_oauth_state()
    server = run_loopback_server(state)
    redirect_uri = server.redirect_uri
    try:
        params = {
            "response_type": "code",
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "scope": GOOGLE_OAUTH_SCOPE_PARAM,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
        }
        url = f"{google_authorize_url()}?{urllib.parse.urlencode(params)}"
        print_fn("Open this URL in your browser to connect Google (read-only):")
        print_fn(url)
        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        code = server.wait_for_code()
        token = _exchange_code_sync(code, verifier, client, redirect_uri)
        save_token_after_validation(token)
        return "Google is connected (read-only Gmail and Calendar)."
    except RuntimeError as exc:
        if str(exc) == "scope_mismatch":
            return connect_scope_mismatch_message()
        return "Connect failed. Check the client JSON and try again."
    except LoopbackOAuthError:
        return "Connect failed or timed out. Try \"connect Google\" again."
    except Exception:
        logger.exception("google connect failed")
        return "Connect failed. Check the client JSON and try again."
    finally:
        server.shutdown()
        server.server_close()
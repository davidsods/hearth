"""HEA-258 architecture review: OAuth scopes, GET-only API, loopback (stdlib hermetic)."""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from urllib.parse import urlencode

import httpx
import pytest

from hearth_nb.egress_hosts import GOOGLE_CONNECT_HOSTS
from hearth_nb.google.http_client import GoogleApiHttpError, GoogleReadOnlyClient, assert_get_only_method
from hearth_nb.google.loopback_server import run_loopback_server
from hearth_nb.google.oauth_flow import complete_connect_from_callback, connect_scope_mismatch_message
from hearth_nb.google.pkce import generate_oauth_state, state_matches
from hearth_nb.google.scopes import GOOGLE_OAUTH_SCOPE_PARAM, REQUESTED_SCOPES, scopes_match_requested
from hearth_nb.keychain import memory_keychain_backend, set_backend_for_tests
from hearth_nb.google.eval_socket_guard import block_non_loopback_connects
from hearth_nb_dev.eval.google_fixture import apply_google_eval_fixture, clear_google_eval_fixture


@pytest.fixture(autouse=True)
def _hermetic_google() -> None:
    set_backend_for_tests(memory_keychain_backend())
    yield
    clear_google_eval_fixture()
    set_backend_for_tests(None)


def test_requested_scopes_exact_pair() -> None:
    assert scopes_match_requested(REQUESTED_SCOPES)
    assert "calendar.readonly" not in GOOGLE_OAUTH_SCOPE_PARAM
    assert "calendar.events.readonly" in GOOGLE_OAUTH_SCOPE_PARAM


def test_get_only_enforcement() -> None:
    with pytest.raises(GoogleApiHttpError, match="method_not_allowed"):
        assert_get_only_method("POST")


def test_read_only_client_rejects_non_allowlisted_host(monkeypatch: pytest.MonkeyPatch) -> None:
    client = GoogleReadOnlyClient()
    with pytest.raises(GoogleApiHttpError, match="host_not_allowed"):
        client.get_json("https://evil.example/x", tool="gmail_read_recent", headers={})


def test_read_only_client_uses_get_not_post(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"messages": []}

    def _get(self, url: str, headers: dict) -> _Resp:  # noqa: ANN001
        seen.append(url)
        return _Resp()

    def _post(*_a: object, **_k: object) -> None:
        raise AssertionError("POST must not be used for Gmail/Calendar reads")

    with patch.object(httpx.Client, "get", _get), patch.object(httpx.Client, "post", _post):
        GoogleReadOnlyClient().get_json(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            tool="gmail_read_recent",
            headers={"Authorization": "Bearer x"},
        )
    assert seen


def test_oauth_scope_mismatch_discards_token(monkeypatch: pytest.MonkeyPatch) -> None:
    meta = {
        "google_eval": True,
        "google_eval_oauth": {"scope": "https://www.googleapis.com/auth/gmail.readonly"},
        "google_eval_client_json": {
            "installed": {"client_id": "cid.apps.googleusercontent.com", "redirect_uris": ["http://127.0.0.1:9/"]}
        },
        "google_eval_connect": {
            "callback_url": "http://127.0.0.1:9/?code=c1&state=s1",
            "code_verifier": "v",
            "state": "s1",
        },
    }
    apply_google_eval_fixture(meta)
    with pytest.raises(RuntimeError, match="scope_mismatch"):
        complete_connect_from_callback(
            meta["google_eval_connect"]["callback_url"],
            verifier="v",
            state="s1",
            redirect_uri="http://127.0.0.1:9/",
        )
    msg = connect_scope_mismatch_message()
    assert "unexpected permissions" in msg.lower()


def test_loopback_accepts_single_callback_with_constant_time_state() -> None:
    state = generate_oauth_state()
    server = run_loopback_server(state)
    try:
        port = server.server_address[1]
        assert port != 1455
        url = f"http://127.0.0.1:{port}/?{urlencode({'code': 'abc', 'state': state})}"

        def _fetch() -> None:
            with httpx.Client(timeout=5.0) as client:
                client.get(url)

        threading.Thread(target=_fetch, daemon=True).start()
        code = server.wait_for_code(timeout_sec=10)
        assert code == "abc"
        assert state_matches(state, state)
    finally:
        server.shutdown()
        server.server_close()


def test_eval_google_fixture_blocks_non_loopback_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    meta = {"google_eval": True}
    apply_google_eval_fixture(meta)
    token_url = __import__("os").environ["HEARTH_GOOGLE_OAUTH_TOKEN_URL"]
    with block_non_loopback_connects():
        with httpx.Client(timeout=2.0) as client:
            r = client.get(token_url.replace("/token", "/ping"))
            assert r.status_code == 200
        with pytest.raises(OSError, match="non-loopback"):
            socket.create_connection(("example.com", 80), timeout=1)


def test_egress_allowlist_excludes_accounts_google() -> None:
    assert "accounts.google.com" not in GOOGLE_CONNECT_HOSTS
    assert "oauth2.googleapis.com" in GOOGLE_CONNECT_HOSTS
    assert "gmail.googleapis.com" in GOOGLE_CONNECT_HOSTS


def test_he242_loopback_connect_allowed_for_oauth_callback() -> None:
    from hearth_nb.egress_policy import _loopback_connect_allowed

    assert _loopback_connect_allowed("127.0.0.1", 18765, ["127.0.0.1"]) is True
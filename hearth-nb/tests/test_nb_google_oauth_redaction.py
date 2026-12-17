"""HEA-259: Google OAuth secret redaction and canary scan (hermetic)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from hearth_nb import tracing as nb_tracing
from hearth_nb.app import HearthSettings, load_settings
from hearth_nb.secret_redaction import (
    redact_credentials,
    redact_secrets,
    register_exact_secret,
    unregister_exact_secret,
)
from google_oauth_canary import (
    CANARY_CODE_VERIFIER,
    CANARY_EXACT_ONLY,
    CANARY_GOOGLE_ACCESS,
    CANARY_GOOGLE_CLIENT_SECRET,
    CANARY_GOOGLE_REFRESH,
    CANARY_OAUTH_CODE,
    CANARY_OAUTH_STATE,
    _oauth_flow_canaries,
    assert_no_canaries_in_sinks,
    build_canary_payload,
    collect_mocked_oauth_flow_sinks,
    collect_redaction_sinks,
    find_canary_leaks,
)


@pytest.fixture(autouse=True)
def _fresh_tracing_runtimes() -> None:
    nb_tracing._RUNTIMES.clear()
    yield
    for rt in list(nb_tracing._RUNTIMES.values()):
        rt.store.close()
    nb_tracing._RUNTIMES.clear()


@pytest.fixture(autouse=True)
def _loopback_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))


def _settings(tmp_path: Path) -> HearthSettings:
    base = load_settings()
    return HearthSettings(
        ollama_base_url=base.ollama_base_url,
        ollama_model=base.ollama_model,
        ollama_num_ctx=base.ollama_num_ctx,
        ollama_api_key=base.ollama_api_key,
        ollama_keep_alive=base.ollama_keep_alive,
        ollama_preload_on_startup=base.ollama_preload_on_startup,
        ollama_reasoning_effort=base.ollama_reasoning_effort,
        data_dir=tmp_path / "data",
        intent_router_mode=base.intent_router_mode,
        tracing_enabled=True,
        tracing_max_turns=base.tracing_max_turns,
        tracing_max_mb=base.tracing_max_mb,
        telegram_allowed_chat_ids=(1122334455,),
    )


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        (f"tok={CANARY_GOOGLE_ACCESS}", CANARY_GOOGLE_ACCESS),
        (f"refresh={CANARY_GOOGLE_REFRESH}", CANARY_GOOGLE_REFRESH),
        (f"x{CANARY_GOOGLE_REFRESH}", CANARY_GOOGLE_REFRESH),
        (f"token={CANARY_GOOGLE_REFRESH}", CANARY_GOOGLE_REFRESH),
        (f"secret={CANARY_GOOGLE_CLIENT_SECRET}", CANARY_GOOGLE_CLIENT_SECRET),
        (
            f"https://localhost/cb?code={CANARY_OAUTH_CODE}&state={CANARY_OAUTH_STATE}",
            CANARY_OAUTH_CODE,
        ),
        (f"https://localhost/cb?state={CANARY_OAUTH_STATE}", CANARY_OAUTH_STATE),
        (f"https://localhost/cb?code_verifier={CANARY_CODE_VERIFIER}", CANARY_CODE_VERIFIER),
        (
            '{"refresh_token": "' + CANARY_GOOGLE_REFRESH + '"}',
            CANARY_GOOGLE_REFRESH,
        ),
        (
            '{"access_token": "' + CANARY_GOOGLE_ACCESS + '"}',
            CANARY_GOOGLE_ACCESS,
        ),
        (
            '{"client_secret": "' + CANARY_GOOGLE_CLIENT_SECRET + '"}',
            CANARY_GOOGLE_CLIENT_SECRET,
        ),
        (
            '{"code_verifier": "' + CANARY_CODE_VERIFIER + '"}',
            CANARY_CODE_VERIFIER,
        ),
        (
            '{"code": "' + CANARY_OAUTH_CODE + '", "state": "' + CANARY_OAUTH_STATE + '"}',
            CANARY_OAUTH_CODE,
        ),
        (
            "{'code': '" + CANARY_OAUTH_CODE + "', 'state': '" + CANARY_OAUTH_STATE + "'}",
            CANARY_OAUTH_STATE,
        ),
        (
            f"code={CANARY_OAUTH_CODE}&grant_type=authorization_code&state={CANARY_OAUTH_STATE}",
            CANARY_OAUTH_CODE,
        ),
        (f"received {CANARY_OAUTH_CODE} from redirect", CANARY_OAUTH_CODE),
    ],
)
def test_google_oauth_patterns_redact(raw: str, needle: str) -> None:
    redacted = redact_credentials(raw)
    assert needle not in redacted
    assert "<REDACTED>" in redacted


def test_refresh_token_pattern_does_not_mangle_url_path_segments() -> None:
    raw = "GET https://api.example.com/v1//path/resource ok"
    assert redact_credentials(raw) == raw


def test_exact_secret_registry_redacts_outside_patterns() -> None:
    try:
        register_exact_secret(CANARY_EXACT_ONLY)
        raw = f"rotating {CANARY_EXACT_ONLY} value"
        assert CANARY_EXACT_ONLY not in redact_secrets(raw)
    finally:
        unregister_exact_secret(CANARY_EXACT_ONLY)
    assert CANARY_EXACT_ONLY in redact_secrets(f"rotating {CANARY_EXACT_ONLY} value")


def test_canary_scan_never_leaks_via_logs_or_traces(tmp_path: Path) -> None:
    sinks = collect_redaction_sinks(tmp_path, settings_factory=_settings)
    assert_no_canaries_in_sinks(sinks)


def test_register_live_secret_redaction_covers_traces_and_logs(tmp_path: Path) -> None:
    live_only = "hearth-live-oauth-token-not-matching-ya29-shape-259"
    settings = _settings(tmp_path)
    rt = nb_tracing.get_tracing(settings)
    assert rt is not None
    try:
        nb_tracing.register_live_secret_redaction(live_only)
        with rt.turn(
            source="test",
            channel="test",
            chat_id="1122334455",
            user_message=f"secret {live_only}",
        ) as turn:
            turn.final_reply = live_only
        trace = rt.store.full_trace(turn.trace_id)
        assert trace is not None
        blob = json.dumps(trace)
        assert live_only not in blob
        assert live_only not in redact_secrets(f"log line {live_only}")
    finally:
        from hearth_nb.secret_redaction import unregister_exact_secret

        unregister_exact_secret(live_only)


def test_mocked_oauth_flow_scans_logs_and_traces_without_leaks(tmp_path: Path) -> None:
    sinks = collect_mocked_oauth_flow_sinks(tmp_path, settings_factory=_settings)
    assert_no_canaries_in_sinks(sinks, _oauth_flow_canaries())


def test_keychain_token_load_registers_live_trace_redaction(tmp_path: Path) -> None:
    from hearth_nb.google.models import GoogleOAuthToken
    from hearth_nb.google.oauth_storage import KeychainGoogleTokenStorage
    from hearth_nb.google.scopes import REQUESTED_SCOPES
    from hearth_nb.keychain import memory_keychain_backend, set_backend_for_tests

    live_access = "ya29.LiveAccessFromKeychainLoadHermetic259"
    live_refresh = "1//LiveRefreshFromKeychainLoadHermetic259"
    set_backend_for_tests(memory_keychain_backend())
    storage = KeychainGoogleTokenStorage()
    try:
        storage.save(
            GoogleOAuthToken(
                access=live_access,
                refresh=live_refresh,
                expires=9_999_999_999_000,
                scopes=REQUESTED_SCOPES,
            )
        )
        storage.load()
        settings = _settings(tmp_path)
        rt = nb_tracing.get_tracing(settings)
        assert rt is not None
        with rt.turn(
            source="test",
            channel="test",
            chat_id="1122334455",
            user_message=f"tokens {live_access} {live_refresh}",
        ) as turn:
            turn.final_reply = live_access
        blob = json.dumps(rt.store.full_trace(turn.trace_id))
        assert live_access not in blob
        assert live_refresh not in blob
    finally:
        storage.clear()
        set_backend_for_tests(None)
        from hearth_nb.secret_redaction import unregister_exact_secret

        unregister_exact_secret(live_access)
        unregister_exact_secret(live_refresh)


def test_trace_db_dump_has_no_google_canaries(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    payload = build_canary_payload()
    rt = nb_tracing.get_tracing(settings)
    assert rt is not None
    with rt.turn(
        source="test",
        channel="test",
        chat_id="1122334455",
        user_message=payload,
    ) as turn:
        turn.final_reply = payload
    db_path = nb_tracing.traces_db_path(settings)
    with sqlite3.connect(db_path) as conn:
        dump = "\n".join(conn.iterdump())
    assert not find_canary_leaks(dump)
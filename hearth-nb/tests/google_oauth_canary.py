"""Synthetic Google OAuth canaries and a log/trace redaction scan helper (HEA-258)."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Sequence
from io import StringIO
from pathlib import Path

from hearth_nb import tracing as nb_tracing
from hearth_nb.channels.telegram import _SecretLogFilter
from hearth_nb.secret_redaction import (
    redact_secrets,
    register_exact_secret,
    unregister_exact_secret,
)

# Fake values only — mimic real shapes without using real credentials.
CANARY_GOOGLE_ACCESS = "ya29.FakeCanaryAccessTokenForHearthHermeticTests_xxxxx"
CANARY_GOOGLE_REFRESH = "1//FakeCanaryRefreshTokenForHearthHermeticTestsOnly"
CANARY_GOOGLE_CLIENT_SECRET = "GOCSPX-FakeCanaryClientSecretForHermeticTests"
CANARY_OAUTH_CODE = "4/0FakeCanaryAuthCodeForHearthHermeticTestsOnly_xx"
CANARY_OAUTH_STATE = "fakeCanaryOauthStateHermeticTestValueABCDEF"
CANARY_CODE_VERIFIER = "fake_canary_code_verifier_hermetic_test_value_12345"
CANARY_EXACT_ONLY = "hearth-exact-registry-canary-secret-value-258"


def all_canaries() -> tuple[str, ...]:
    return (
        CANARY_GOOGLE_ACCESS,
        CANARY_GOOGLE_REFRESH,
        CANARY_GOOGLE_CLIENT_SECRET,
        CANARY_OAUTH_CODE,
        CANARY_OAUTH_STATE,
        CANARY_CODE_VERIFIER,
        CANARY_EXACT_ONLY,
    )


def _oauth_callback_url(code: str, state: str, code_verifier: str) -> str:
    return (
        "https://localhost/oauth/callback"
        f"?code={code}&state={state}&code_verifier={code_verifier}"
    )


def _oauth_json_blob(
    access: str,
    refresh: str,
    client_secret: str,
    code_verifier: str,
    *,
    code: str,
    state: str,
) -> str:
    return json.dumps(
        {
            "access_token": access,
            "refresh_token": refresh,
            "client_secret": client_secret,
            "code_verifier": code_verifier,
            "code": code,
            "state": state,
        }
    )


def _oauth_form_body(code: str, state: str) -> str:
    return f"code={code}&grant_type=authorization_code&state={state}"


def build_canary_payload(*, include_exact_registry: bool = False) -> str:
    """One string planting every canary shape for redaction-path exercises."""
    parts = [
        f"access {CANARY_GOOGLE_ACCESS}",
        f"refresh {CANARY_GOOGLE_REFRESH}",
        f"secret {CANARY_GOOGLE_CLIENT_SECRET}",
        f"bare_auth_code {CANARY_OAUTH_CODE}",
        _oauth_callback_url(CANARY_OAUTH_CODE, CANARY_OAUTH_STATE, CANARY_CODE_VERIFIER),
        _oauth_form_body(CANARY_OAUTH_CODE, CANARY_OAUTH_STATE),
        _oauth_json_blob(
            CANARY_GOOGLE_ACCESS,
            CANARY_GOOGLE_REFRESH,
            CANARY_GOOGLE_CLIENT_SECRET,
            CANARY_CODE_VERIFIER,
            code=CANARY_OAUTH_CODE,
            state=CANARY_OAUTH_STATE,
        ),
        (
            "{'code': '" + CANARY_OAUTH_CODE + "', 'state': '" + CANARY_OAUTH_STATE + "'}"
        ),
    ]
    if include_exact_registry:
        parts.insert(3, f"exact {CANARY_EXACT_ONLY}")
    return "\n".join(parts)


def find_canary_leaks(text: str, canaries: Sequence[str] = all_canaries()) -> list[str]:
    return [canary for canary in canaries if canary in text]


def _emit_through_log_pipeline(payload: str) -> str:
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(_SecretLogFilter(()))
    handler.setFormatter(logging.Formatter("%(message)s"))

    log = logging.getLogger("hearth.test.google_oauth_canary")
    log.handlers.clear()
    log.propagate = False
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    def _boom() -> None:
        raise RuntimeError(payload)

    try:
        log.info("oauth step %s", payload)
        _boom()
    except RuntimeError:
        log.exception("oauth failed")
    finally:
        log.removeHandler(handler)

    return stream.getvalue()


def collect_redaction_sinks(
    tmp_path: Path,
    *,
    settings_factory: object,
    chat_id: str = "1122334455",
) -> list[str]:
    """Run representative log and trace writes; return every text sink to scan."""
    register_exact_secret(CANARY_EXACT_ONLY)
    try:
        payload = build_canary_payload(include_exact_registry=True)
        sinks: list[str] = [redact_secrets(payload), _emit_through_log_pipeline(payload)]

        settings = settings_factory(tmp_path)  # type: ignore[operator,call-arg]
        rt = nb_tracing.get_tracing(settings)
        assert rt is not None
        trace_id = ""
        with rt.turn(
            source="hearth-nb",
            channel="hearth-nb",
            chat_id=chat_id,
            user_message=payload,
        ) as turn:
            trace_id = turn.trace_id
            turn.final_reply = payload
            red = rt.redactor
            rt.store.insert_span(
                {
                    "trace_id": trace_id,
                    "span_id": "oauth1",
                    "parent_span_id": None,
                    "name": "oauth.connect",
                    "kind": "hearth",
                    "started_at": turn.started_at,
                    "duration_ms": 1.0,
                    "status": "ok",
                    "error": None,
                    "attrs": {
                        "callback": red.text(_oauth_callback_url(
                            CANARY_OAUTH_CODE,
                            CANARY_OAUTH_STATE,
                            CANARY_CODE_VERIFIER,
                        )),
                        "token_json": red.text(_oauth_json_blob(
                            CANARY_GOOGLE_ACCESS,
                            CANARY_GOOGLE_REFRESH,
                            CANARY_GOOGLE_CLIENT_SECRET,
                            CANARY_CODE_VERIFIER,
                            code=CANARY_OAUTH_CODE,
                            state=CANARY_OAUTH_STATE,
                        )),
                        "form_body": red.text(
                            _oauth_form_body(CANARY_OAUTH_CODE, CANARY_OAUTH_STATE)
                        ),
                    },
                }
            )
            rt.store.insert_event(
                trace_id,
                "oauth.canary",
                {"payload": red.text(payload, nb_tracing.MAX_MESSAGE_CHARS)},
                turn.started_at,
            )

        trace_json = json.dumps(rt.store.full_trace(trace_id))
        sinks.append(trace_json)

        db_path = nb_tracing.traces_db_path(settings)
        with sqlite3.connect(db_path) as conn:
            sinks.append("\n".join(conn.iterdump()))
        return sinks
    finally:
        for canary in all_canaries():
            unregister_exact_secret(canary)


def assert_no_canaries_in_sinks(
    sinks: Iterable[str],
    canaries: Sequence[str] = all_canaries(),
) -> None:
    leaks: list[str] = []
    for sink in sinks:
        leaks.extend(find_canary_leaks(sink, canaries))
    if leaks:
        unique = ", ".join(dict.fromkeys(leaks))
        raise AssertionError(f"canary secret(s) leaked in logs or traces: {unique}")
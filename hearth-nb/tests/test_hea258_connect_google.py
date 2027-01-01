"""HEA-258 C twins for evals/features/hea258-connect-google.yaml."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
import yaml

from hearth_nb.google.connect_turn import handle_google_connect_turn
from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.google.gmail_turn import handle_google_mail_turn
from hearth_nb.google.oauth_flow import is_google_connected
from hearth_nb.google.oauth_storage import KeychainGoogleTokenStorage
from hearth_nb.keychain import memory_keychain_backend, set_backend_for_tests
from hearth_nb.google.eval_socket_guard import block_non_loopback_connects
from hearth_nb_dev.eval.google_fixture import apply_google_eval_fixture, clear_google_eval_fixture

_YAML = Path(__file__).resolve().parents[2] / "evals/features/hea258-connect-google.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_SYNTHETIC_REFRESH = "1//synthetic-eval-refresh-token-value"


@pytest.fixture(autouse=True)
def _hermetic_keychain() -> None:
    set_backend_for_tests(memory_keychain_backend())
    with block_non_loopback_connects():
        yield
    clear_google_eval_fixture()
    set_backend_for_tests(None)


def _env(meta: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
    for key, value in meta.items():
        if isinstance(key, str) and key.startswith("HEARTH_NB_"):
            monkeypatch.setenv(key, str(value))


def test_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", raising=False)
    assert nb_google_connect_enabled() is False


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case_handlers(case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    meta = dict(case["metadata"])
    _env(meta, monkeypatch)
    apply_google_eval_fixture(meta)
    prompt = case["inputs"]["prompt"]
    if "connect" in prompt.lower() or "disconnect" in prompt.lower():
        reply = handle_google_connect_turn(prompt)
    else:
        reply = handle_google_mail_turn(prompt)
        if reply is None:
            from hearth_nb.calendar_read import (
                format_calendar_reply,
                list_events_for_query,
                parse_calendar_query,
            )
            from hearth_nb.reminders.runtime import default_user_timezone

            if "tomorrow" in prompt.lower():
                from hearth_nb_dev.eval.calendar_fixture import apply_calendar_eval_fixture

                apply_calendar_eval_fixture(meta)
                query = parse_calendar_query(prompt, tz_name=default_user_timezone())
                result = list_events_for_query(query)
                reply = format_calendar_reply(query, result)
    assert reply is not None
    behavior = next(ev["HearthBehaviorCheck"] for ev in case["evaluators"] if "HearthBehaviorCheck" in ev)
    for needle in behavior.get("require_substrings") or []:
        assert needle in reply, reply
    for needle in behavior.get("forbid_substrings") or []:
        assert needle.lower() not in reply.lower(), reply


def test_scope_mismatch_does_not_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = next(c for c in _CASES if c["name"] == "scope-mismatch-refused")
    meta = dict(case["metadata"])
    _env(meta, monkeypatch)
    apply_google_eval_fixture(meta)
    reply = handle_google_connect_turn(case["inputs"]["prompt"])
    assert reply is not None
    assert "unexpected permissions" in reply.lower()
    assert not is_google_connected()


def test_connect_stores_token_only_in_keychain(
    monkeypatch: pytest.MonkeyPatch,
    case_name: str = "fixture-connect-keychain-only",
) -> None:
    case = next(c for c in _CASES if c["name"] == case_name)
    meta = dict(case["metadata"])
    _env(meta, monkeypatch)
    apply_google_eval_fixture(meta)
    reply = handle_google_connect_turn(case["inputs"]["prompt"])
    assert reply is not None and "connected" in reply.lower()
    assert is_google_connected()
    db = Path(meta.get("hearth_db") or "data/nb/hearth.db")
    if db.is_file():
        text = db.read_bytes().decode("utf-8", errors="ignore")
        assert _SYNTHETIC_REFRESH not in text
    log = logging.getLogger("hearth_nb_test")
    log.info("connect complete %s", reply)
    assert _SYNTHETIC_REFRESH not in reply


def test_disconnect_clears_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    meta = dict(next(c for c in _CASES if c["name"] == "disconnect-removes-token")["metadata"])
    _env(meta, monkeypatch)
    apply_google_eval_fixture(meta)
    assert is_google_connected()
    reply = handle_google_connect_turn("Disconnect Google")
    assert reply is not None and "read-only access is off" in reply
    assert KeychainGoogleTokenStorage().load() is None


def test_egress_hosts_allowlist_only_google(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.egress_hosts import GOOGLE_CONNECT_HOSTS
    from hearth_nb.egress_proxy_policy import static_connect_allowlist_hosts

    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
    hosts = static_connect_allowlist_hosts()
    for host in GOOGLE_CONNECT_HOSTS:
        assert host in hosts
    assert "accounts.google.com" not in hosts
    assert "evil.example" not in hosts


def test_oauth_secrets_redacted_in_logs() -> None:
    from hearth_nb.secret_redaction import redact_credentials

    raw = json.dumps(
        {
            "access_token": "ya29.synthetic-eval-access-token",
            "refresh_token": _SYNTHETIC_REFRESH,
            "client_secret": "GOCSPX-SyntheticClientSecret",
        }
    )
    redacted = redact_credentials(raw)
    assert "ya29." not in redacted
    assert _SYNTHETIC_REFRESH not in redacted
    assert "GOCSPX-" not in redacted

def test_google_fixture_relative_event_lands_tomorrow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Relative fixture events follow the clock, so "tomorrow" cases never expire."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from hearth_nb.reminders.runtime import default_user_timezone
    from hearth_nb_dev.eval.google_fixture import _event_times

    tz = ZoneInfo(default_user_timezone())
    start, end = _event_times({"day_offset": 1, "hour": 15, "duration_hours": 1})
    assert start.date() == (datetime.now(tz) + timedelta(days=1)).date()
    assert start.hour == 15
    assert end - start == timedelta(hours=1)
    fixed_start, _ = _event_times(
        {"start": "2030-01-02T09:00:00-08:00", "end": "2030-01-02T10:00:00-08:00"}
    )
    assert fixed_start.isoformat() == "2030-01-02T09:00:00-08:00"


def test_google_dataset_has_no_fixed_dates_for_tomorrow_cases() -> None:
    for case in _CASES:
        if "tomorrow" not in case["inputs"]["prompt"].lower():
            continue
        for ev in case["metadata"].get("google_eval_calendar_events") or []:
            assert "start" not in ev, f"{case['name']}: use day_offset, not a fixed date"

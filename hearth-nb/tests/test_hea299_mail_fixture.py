"""HEA-299: fixture mailbox for test lanes (read + draft save only)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from hearth_nb.app import load_settings
from hearth_nb.mail import drafts
from hearth_nb.mail.draft_jxa import assert_draft_jxa_never_transmits
from hearth_nb.mail.fixture import (
    FixtureMailBackend,
    fixture_backend_has_no_send_surface,
    validate_mail_fixture_env,
)
from hearth_nb.mail.runtime import (
    MAIL_BODY_CHAR_CAP,
    FakeMailBackend,
    _backend,
    reset_mail_backend_for_tests,
    set_mail_backend_for_tests,
)
from hearth_nb.send.backend import (
    MailAppSendBackend,
    RecordingSendBackend,
    resolve_send_backend,
)
from hearth_nb.send.delivery import deliver_outbound
from hearth_nb.send.schema import parse_send_request
from hearth_nb.settings import reload_settings

_REPO = Path(__file__).resolve().parents[2]
_MAILBOX = _REPO / "evals/fixtures/mail/hea99-mailbox.json"
_DRAFT_RE = re.compile(r"(saved a draft|updated the draft)", re.IGNORECASE)


@pytest.fixture(autouse=True)
def _no_pytest_mail_override() -> None:
    yield
    reset_mail_backend_for_tests()


@pytest.fixture
def fixture_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    return tmp_path


def test_fixture_backend_refused_without_lane_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    with pytest.raises(ValueError, match="not on a test lane"):
        validate_mail_fixture_env()
    with pytest.raises(ValueError, match="not on a test lane"):
        load_settings()
    with pytest.raises(ValueError, match="not on a test lane"):
        _backend()


def test_fixture_backend_has_no_send_surface(fixture_env: Path) -> None:
    backend = _backend()
    assert isinstance(backend, FixtureMailBackend)
    assert fixture_backend_has_no_send_surface(backend)
    assert_draft_jxa_never_transmits()


def test_three_turn_chain_one_outbox_draft(fixture_env: Path) -> None:
    data_dir = fixture_env / "data"
    chat = "roundtrip"
    first = drafts.handle_draft_turn(
        "reply to Sam saying Thursday works",
        chat_id=chat,
        data_dir=data_dir,
    )
    assert first and _DRAFT_RE.search(first)
    second = drafts.handle_draft_turn(
        "change it to Friday works better",
        chat_id=chat,
        data_dir=data_dir,
    )
    assert second and _DRAFT_RE.search(second)
    third = drafts.handle_draft_turn(
        "change the draft to Friday at 10 works",
        chat_id=chat,
        data_dir=data_dir,
    )
    assert third and _DRAFT_RE.search(third)
    outbox_path = data_dir / "mail_fixture_outbox.json"
    payload = json.loads(outbox_path.read_text(encoding="utf-8"))
    drafts_map = payload.get("drafts") or {}
    assert len(drafts_map) == 1
    entry = next(iter(drafts_map.values()))
    assert entry["message_id"] == "1"
    assert entry["body"] == "Hi Sam,\n\nFriday at 10 works."


def test_neither_env_uses_osascript_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.mail.runtime import OsascriptMailBackend

    monkeypatch.delenv("HEARTH_NB_MAIL_FIXTURE", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    reload_settings()
    assert isinstance(_backend(), OsascriptMailBackend)


def test_test_daemon_marker_alone_enables_fixture_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    validate_mail_fixture_env()
    assert isinstance(_backend(), FixtureMailBackend)


def test_pytest_mail_backend_hook_wins_over_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    fake = FakeMailBackend(())
    set_mail_backend_for_tests(fake)
    assert _backend() is fake


def test_fixture_send_uses_recording_backend_not_osascript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("osascript subprocess must not run in fixture mode")

    monkeypatch.setattr("hearth_nb.send.backend.subprocess.run", boom)
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "mail")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    backend = resolve_send_backend()
    assert isinstance(backend, RecordingSendBackend)


def test_fixture_deliver_outbound_never_calls_osascript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.send.delivery_approval import (
        SendDeliveryMintScope,
        _record_send_delivery_claim,
        bind_send_delivery_mint_scope,
        mint_send_delivery_token_for_claimed_approval,
        payload_hash_for_tool_args,
        reset_send_delivery_mint_scope,
    )

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("osascript subprocess must not run in fixture mode")

    monkeypatch.setattr("hearth_nb.send.backend.subprocess.run", boom)
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "mail")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    tool_args = {
        "recipient": "sam@example.com",
        "channel": "email",
        "text": "hello",
        "subject": "Hi",
    }
    digest = payload_hash_for_tool_args(tool_args)
    _record_send_delivery_claim(approval_id="ap-fixture", chat_id="c", payload_hash=digest)
    scope_token = bind_send_delivery_mint_scope(
        SendDeliveryMintScope(approval_id="ap-fixture", chat_id="c", payload_hash=digest)
    )
    try:
        delivery_token = mint_send_delivery_token_for_claimed_approval(tool_args)
        req = parse_send_request(**tool_args)
        outcome = deliver_outbound(req, delivery_token=delivery_token)
    finally:
        reset_send_delivery_mint_scope(scope_token)
    assert outcome.ok
    assert "Fixture mode: recorded, not sent." in outcome.message


def test_mail_app_send_refuses_when_fixture_active(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("osascript subprocess must not run in fixture mode")

    monkeypatch.setattr("hearth_nb.send.backend.subprocess.run", boom)
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    reload_settings()
    req = parse_send_request(
        recipient="sam@example.com",
        channel="email",
        text="hello",
        subject="Hi",
    )
    outcome = MailAppSendBackend().send(req, idempotency_key="direct")
    assert not outcome.ok
    assert "disabled" in outcome.message.lower()


def test_two_lanes_keep_separate_outboxes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lane_a = tmp_path / "lane-a" / "data"
    lane_b = tmp_path / "lane-b" / "data"
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")

    monkeypatch.setenv("HEARTH_DATA_DIR", str(lane_a))
    reload_settings()
    drafts.handle_draft_turn("reply to Sam saying lane A", chat_id="a", data_dir=lane_a)

    monkeypatch.setenv("HEARTH_DATA_DIR", str(lane_b))
    reload_settings()
    drafts.handle_draft_turn("reply to Sam saying lane B", chat_id="b", data_dir=lane_b)

    a_drafts = json.loads((lane_a / "mail_fixture_outbox.json").read_text())["drafts"]
    b_drafts = json.loads((lane_b / "mail_fixture_outbox.json").read_text())["drafts"]
    assert len(a_drafts) == 1
    assert len(b_drafts) == 1
    assert next(iter(a_drafts.values()))["body"] != next(iter(b_drafts.values()))["body"]


def test_fixture_refuses_production_data_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    prod_data = home / "Library" / "Application Support" / "Hearth" / "data"
    prod_data.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(prod_data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    with pytest.raises(ValueError, match="production Application Support"):
        load_settings()
    with pytest.raises(ValueError, match="production Application Support"):
        _backend()


def test_fixture_refuses_production_data_dir_lowercase_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    prod_data = home / "library" / "application support" / "hearth" / "lane"
    prod_data.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(prod_data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    with pytest.raises(ValueError, match="production Application Support"):
        load_settings()


def test_fixture_refuses_production_data_dir_when_home_differs_from_passwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    real_home = tmp_path / "real-home"
    prod_data = real_home / "Library" / "Application Support" / "Hearth" / "data"
    prod_data.mkdir(parents=True)

    class _Passwd:
        pw_dir = str(real_home)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(
        "hearth_nb.mail.fixture.pwd.getpwuid",
        lambda _uid: _Passwd(),
    )
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(prod_data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    with pytest.raises(ValueError, match="production Application Support"):
        load_settings()


def test_fixture_read_message_truncates_body_like_osascript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    long_body = "b" * (MAIL_BODY_CHAR_CAP + 50)
    mailbox = tmp_path / "mbox.json"
    mailbox.write_text(
        json.dumps(
            [
                {
                    "message_id": "9",
                    "sender": "a@example.com",
                    "subject": "long",
                    "date": "2026-01-01",
                    "body": long_body,
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(mailbox))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    backend = _backend()
    assert isinstance(backend, FixtureMailBackend)
    result = backend.read_message(message_id="9")
    body = result.messages[0].body
    assert len(body) <= MAIL_BODY_CHAR_CAP
    assert body.endswith("…")
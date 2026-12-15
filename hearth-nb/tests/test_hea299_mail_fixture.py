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
    FakeMailBackend,
    OsascriptMailBackend,
    _backend,
    reset_mail_backend_for_tests,
    set_mail_backend_for_tests,
)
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
    monkeypatch.setenv("HEARTH_NB_TEST_LANE", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    return tmp_path


def test_fixture_backend_refused_without_lane_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.delenv("HEARTH_NB_TEST_LANE", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    with pytest.raises(ValueError, match="not on a test lane"):
        validate_mail_fixture_env()
    with pytest.raises(ValueError, match="not on a test lane"):
        load_settings()
    backend = _backend()
    assert isinstance(backend, OsascriptMailBackend)


def test_fixture_backend_has_no_send_method(fixture_env: Path) -> None:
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
    monkeypatch.delenv("HEARTH_NB_MAIL_FIXTURE", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_LANE", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    reload_settings()
    assert isinstance(_backend(), OsascriptMailBackend)


def test_test_daemon_marker_alone_enables_fixture_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.delenv("HEARTH_NB_TEST_LANE", raising=False)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    validate_mail_fixture_env()
    assert isinstance(_backend(), FixtureMailBackend)


def test_pytest_mail_backend_hook_wins_over_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_FIXTURE", str(_MAILBOX))
    monkeypatch.setenv("HEARTH_NB_TEST_LANE", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    reload_settings()
    fake = FakeMailBackend(())
    set_mail_backend_for_tests(fake)
    assert _backend() is fake
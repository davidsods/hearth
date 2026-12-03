"""Telegram getMe validation (mocked HTTP)."""

from __future__ import annotations

from unittest.mock import MagicMock

from hearth_daemon.telegram_client import validate_bot_token

_FAKE_TOKEN = "123456789:AAFakeTokenForTestsOnlyxxxxxxxx"


def test_validate_bot_token_success() -> None:
    client = MagicMock()
    client.get.return_value.json.return_value = {
        "ok": True,
        "result": {"username": "hearth_test_bot", "first_name": "Hearth"},
    }
    ok, detail, username = validate_bot_token(_FAKE_TOKEN, client=client)
    assert ok is True
    assert username == "hearth_test_bot"
    assert _FAKE_TOKEN not in detail
    assert "Hearth" in detail


def test_validate_bot_token_rejected() -> None:
    client = MagicMock()
    client.get.return_value.json.return_value = {
        "ok": False,
        "description": "Unauthorized",
    }
    ok, detail, _ = validate_bot_token(_FAKE_TOKEN, client=client)
    assert ok is False
    assert _FAKE_TOKEN not in detail
    assert "Unauthorized" in detail
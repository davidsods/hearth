"""Telegram entrypoint must keep test-bot getMe verification."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.channels import telegram as tg_mod
from hearth_nb.test_bot_token import TOKEN_ENV_VAR


def test_resolve_telegram_token_verifies_test_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text("HEARTH_TELEGRAM_BOT_TOKEN=123456789:AAFakeToken\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_ALLOWED_TEST_BOT_IDS", "111:hearth_test_davidsods_bot")
    monkeypatch.delenv(TOKEN_ENV_VAR, raising=False)

    calls: list[str] = []

    def _fake_verify(token: str, *, bot: str | None = None) -> str:
        calls.append(token)
        return "hearth_test_davidsods_bot"

    monkeypatch.setattr(tg_mod, "verify_test_bot_token", _fake_verify)
    token = tg_mod._resolve_telegram_token()
    assert token.startswith("123456789:")
    assert calls == [token]


def test_resolve_telegram_token_raises_when_verify_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text("HEARTH_TELEGRAM_BOT_TOKEN=123456789:AAFakeToken\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_ALLOWED_TEST_BOT_IDS", "111:hearth_test_davidsods_bot")

    def _reject(_token: str, *, bot: str | None = None) -> str:
        raise RuntimeError("getMe refused")

    monkeypatch.setattr(tg_mod, "verify_test_bot_token", _reject)
    with pytest.raises(RuntimeError, match="getMe refused"):
        tg_mod._resolve_telegram_token()
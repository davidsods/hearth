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


_PROBE = "000000000:FAKE_TOKEN_NOT_REAL"
_TEST_BOT = "hearth_test_davidsods_bot"
_TEST_ID = 111


def _allow_test_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_ALLOWED_TEST_BOT_IDS", f"{_TEST_ID}:{_TEST_BOT}")


def _mock_get_me(monkeypatch: pytest.MonkeyPatch, bot_id: object, username: str) -> list[str]:
    from hearth_nb import test_bot_token as tokens

    seen: list[str] = []

    def _fetch(token: str) -> dict[str, object]:
        seen.append(token)
        return {"ok": True, "result": {"id": bot_id, "is_bot": True, "username": username}}

    monkeypatch.setattr(tokens, "_fetch_get_me", _fetch)
    return seen


def test_resolve_telegram_token_real_getme_accepts_matching_id_and_username(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uses the real verify_test_bot_token check; only the HTTP getMe body is fake."""
    home = tmp_path / "home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={_PROBE}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_NB_TOKEN_FILE", raising=False)
    _allow_test_bot(monkeypatch)
    seen = _mock_get_me(monkeypatch, _TEST_ID, _TEST_BOT)

    token = tg_mod._resolve_telegram_token()
    assert token == _PROBE
    assert seen == [_PROBE]


def test_test_bot_token_env_is_used_only_after_getme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_NB_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.delenv("HEARTH_TEST_BOT_USERNAME", raising=False)
    monkeypatch.setenv("HEARTH_TEST_BOT_TOKEN", _PROBE)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: True)
    _allow_test_bot(monkeypatch)
    secrets = tmp_path / "Library/Application Support/Hearth/secrets"
    secrets.mkdir(parents=True)
    (secrets / "telegram-bot-token").write_text("999999999:FAKE_PROD_NOT_USED\n", encoding="utf-8")
    seen = _mock_get_me(monkeypatch, _TEST_ID, _TEST_BOT)

    token = tg_mod._resolve_telegram_token()
    assert token == _PROBE
    assert seen == [_PROBE]


def test_keychain_test_token_requires_getme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_NB_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HEARTH_TEST_BOT_TOKEN", raising=False)
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.setenv("HEARTH_TEST_BOT_USERNAME", _TEST_BOT)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: True)
    _allow_test_bot(monkeypatch)
    monkeypatch.setattr(
        "hearth_nb.test_bot_token.read_keychain_token",
        lambda _username: _PROBE,
    )

    _mock_get_me(monkeypatch, 1, "not_allowed")
    with pytest.raises(RuntimeError, match="Refusing to use it") as caught:
        tg_mod._resolve_telegram_token()
    assert _PROBE not in str(caught.value)

    _mock_get_me(monkeypatch, _TEST_ID, _TEST_BOT)
    token = tg_mod._resolve_telegram_token()
    assert token == _PROBE


def test_resolve_telegram_token_real_getme_refuses_mismatched_username(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={_PROBE}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("HEARTH_NB_TOKEN_FILE", raising=False)
    _allow_test_bot(monkeypatch)
    _mock_get_me(monkeypatch, _TEST_ID, "hearth_davidsods_bot")

    with pytest.raises(RuntimeError, match="does not match the allowed test bot") as caught:
        tg_mod._resolve_telegram_token()
    assert _PROBE not in str(caught.value)


def test_explicit_file_accepted_only_when_getme_id_and_username_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.telegram_token_source import classify_token_file_path

    home = tmp_path / "home"
    token_file = home / "not-a-known-slot"
    token_file.parent.mkdir(parents=True)
    token_file.write_text(_PROBE + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv("HEARTH_NB_TOKEN_FILE", str(token_file))
    monkeypatch.delenv(TOKEN_ENV_VAR, raising=False)
    _allow_test_bot(monkeypatch)

    from hearth_nb.telegram_token_source import TokenSourceKind

    ref = classify_token_file_path(token_file, home)
    assert ref.kind != TokenSourceKind.TEST
    assert ref.identifier == "explicit-token-file"

    _mock_get_me(monkeypatch, 999, "hearth_davidsods_bot")
    with pytest.raises(RuntimeError, match="not an allowed test bot") as refused:
        tg_mod._resolve_telegram_token()
    assert _PROBE not in str(refused.value)

    _mock_get_me(monkeypatch, _TEST_ID, _TEST_BOT)
    assert tg_mod._resolve_telegram_token() == _PROBE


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
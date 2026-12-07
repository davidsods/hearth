from __future__ import annotations

from pathlib import Path

from hearth_nb.test_bot_token import find_test_bot_token, test_bot_env_path, test_bot_vault_path


def test_find_test_bot_token_prefers_nb_test_vault(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    vault = test_bot_vault_path()
    vault.parent.mkdir(parents=True)
    vault.write_text("vault-token\n", encoding="utf-8")
    test_bot_env_path().parent.mkdir(parents=True, exist_ok=True)
    test_bot_env_path().write_text("HEARTH_TELEGRAM_BOT_TOKEN=env-token\n", encoding="utf-8")
    assert find_test_bot_token() == "vault-token"


def test_find_test_bot_token_reads_test_bot_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    test_bot_env_path().parent.mkdir(parents=True, exist_ok=True)
    test_bot_env_path().write_text("HEARTH_TELEGRAM_BOT_TOKEN=from-env\n", encoding="utf-8")
    assert find_test_bot_token() == "from-env"
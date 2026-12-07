from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.cutover import (
    assert_nb_bootstrap_allowed,
    assert_resolved_source_allowed,
    nb_cutover_enabled,
)
from hearth_nb.telegram_token_source import (
    PRODUCTION_VAULT_ID,
    TEST_BOT_ENV_ID,
    TOKEN_FILE_ENV,
    TokenSourceKind,
    locate_production_token_source,
    locate_test_token_source,
    resolve_nb_telegram_token_source,
)


def _production_vault(home: Path) -> None:
    secrets = home / "Library/Application Support/Hearth/secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "telegram-bot-token").write_text("redacted-token\n", encoding="utf-8")


def _test_bot_env(home: Path) -> None:
    hearth = home / ".hearth"
    hearth.mkdir()
    (hearth / "test-bot.env").write_text("HEARTH_TELEGRAM_BOT_TOKEN=test-only\n", encoding="utf-8")


def test_production_source_detected_by_vault_path_only(tmp_path: Path) -> None:
    _production_vault(tmp_path)
    ref = locate_production_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION
    assert ref.identifier == PRODUCTION_VAULT_ID


def test_test_bot_env_source(tmp_path: Path) -> None:
    _test_bot_env(tmp_path)
    ref = locate_test_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.TEST
    assert ref.identifier == TEST_BOT_ENV_ID


def test_production_and_test_on_disk_resolves_test_when_test_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    _test_bot_env(tmp_path)
    ref = resolve_nb_telegram_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.TEST
    assert ref.identifier == TEST_BOT_ENV_ID
    assert_resolved_source_allowed(tmp_path)
    assert_nb_bootstrap_allowed(tmp_path)


def test_test_daemon_missing_test_source_fails_without_production_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    with pytest.raises(RuntimeError, match="refusing to fall back to production"):
        resolve_nb_telegram_token_source(tmp_path)


def test_explicit_token_file_missing_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    monkeypatch.setenv(TOKEN_FILE_ENV, str(tmp_path / "missing-test.env"))
    _production_vault(tmp_path)
    with pytest.raises(RuntimeError, match="refusing to fall back"):
        resolve_nb_telegram_token_source(tmp_path)


def test_cutover_on_resolves_production_when_configured(tmp_path: Path) -> None:
    _production_vault(tmp_path)
    _test_bot_env(tmp_path)
    ref = resolve_nb_telegram_token_source(tmp_path, cutover_enabled=True)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION
    assert ref.identifier == PRODUCTION_VAULT_ID


def test_resolved_production_blocked_without_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_CUTOVER", raising=False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    vault = tmp_path / "Library/Application Support/Hearth/secrets/telegram-bot-token"
    monkeypatch.setenv(TOKEN_FILE_ENV, str(vault))
    ref = resolve_nb_telegram_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION
    assert ref.identifier == PRODUCTION_VAULT_ID
    with pytest.raises(RuntimeError, match=PRODUCTION_VAULT_ID):
        assert_resolved_source_allowed(tmp_path)


def test_bootstrap_allowed_when_only_production_exists_but_run_uses_test_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    _production_vault(tmp_path)
    assert resolve_nb_telegram_token_source(tmp_path) is None
    assert_nb_bootstrap_allowed(tmp_path)


def test_cutover_env_does_not_enable_cutover(monkeypatch: pytest.MonkeyPatch) -> None:
    """Application Support ``.env`` may set HEARTH_NB_CUTOVER; it must be ignored."""
    monkeypatch.setenv("HEARTH_NB_CUTOVER", "1")
    assert nb_cutover_enabled() is False
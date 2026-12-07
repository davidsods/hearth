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
    TokenSourceKind,
    locate_production_token_source,
    locate_test_token_source,
    resolve_nb_telegram_token_source,
)


def _production_vault(home: Path) -> Path:
    secrets = home / "Library/Application Support/Hearth/secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    path = secrets / "telegram-bot-token"
    path.write_text("redacted-token\n", encoding="utf-8")
    return path


def test_production_source_detected_by_vault_path_only(tmp_path: Path) -> None:
    _production_vault(tmp_path)
    ref = locate_production_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION
    assert ref.identifier == PRODUCTION_VAULT_ID


def test_test_bot_env_source(tmp_path: Path) -> None:
    hearth = tmp_path / ".hearth"
    hearth.mkdir()
    (hearth / "test-bot.env").write_text("HEARTH_TELEGRAM_BOT_TOKEN=test-only\n", encoding="utf-8")
    ref = locate_test_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.TEST
    assert ref.identifier == TEST_BOT_ENV_ID


def test_bootstrap_refuses_production_vault_without_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_CUTOVER", raising=False)
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "")
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    with pytest.raises(RuntimeError, match=PRODUCTION_VAULT_ID):
        assert_nb_bootstrap_allowed(tmp_path)


def test_bootstrap_allows_test_bot_env_without_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_CUTOVER", raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    hearth = tmp_path / ".hearth"
    hearth.mkdir()
    (hearth / "test-bot.env").write_text("HEARTH_TELEGRAM_BOT_TOKEN=test-only\n", encoding="utf-8")
    assert_nb_bootstrap_allowed(tmp_path)


def test_resolve_prefers_production_over_test(tmp_path: Path) -> None:
    _production_vault(tmp_path)
    hearth = tmp_path / ".hearth"
    hearth.mkdir()
    (hearth / "test-bot.env").write_text("HEARTH_TELEGRAM_BOT_TOKEN=test-only\n", encoding="utf-8")
    ref = resolve_nb_telegram_token_source(tmp_path)
    assert ref is not None
    assert ref.kind == TokenSourceKind.PRODUCTION


def test_resolved_production_blocked_without_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)
    _production_vault(tmp_path)
    with pytest.raises(RuntimeError, match=PRODUCTION_VAULT_ID):
        assert_resolved_source_allowed(tmp_path)


def test_cutover_env_enables_cutover(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CUTOVER", "1")
    assert nb_cutover_enabled() is True
"""Tests for telegram token vault (no secrets in assertion output)."""

from __future__ import annotations

from pathlib import Path

from hearth_daemon import telegram_token_vault as vault


def test_migrate_from_env_to_vault(tmp_path: Path) -> None:
    home = tmp_path / "home"
    app = vault.app_support_dir(home)
    app.mkdir(parents=True)
    (app / ".env").write_text("HEARTH_TELEGRAM_BOT_TOKEN=123456789:AAFakeTokenForTests\n", encoding="utf-8")
    assert vault.migrate_sources_to_vault(home) is True
    dest = vault.vault_path(home)
    assert dest.is_file()
    assert dest.read_text(encoding="utf-8").strip() == "123456789:AAFakeTokenForTests"
    mode = dest.stat().st_mode & 0o777
    assert mode == 0o600
    secrets_mode = dest.parent.stat().st_mode & 0o777
    assert secrets_mode == 0o700


def test_migrate_idempotent_when_vault_exists(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault.save_token("already-there", home)
    (vault.env_file_path(home).parent).mkdir(parents=True, exist_ok=True)
    vault.env_file_path(home).write_text("HEARTH_TELEGRAM_BOT_TOKEN=other\n", encoding="utf-8")
    assert vault.migrate_sources_to_vault(home) is False
    assert vault.read_token_file(vault.vault_path(home)) == "already-there"


def test_restore_env_from_vault(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault.save_token("vault-only-token", home)
    result = vault.restore_env_from_vault(home)
    assert result == "restored"
    assert vault.extract_token_from_env_file(vault.env_file_path(home)) == "vault-only-token"


def test_purge_removes_vault_and_legacy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault.save_token("purge-me", home)
    legacy = vault.legacy_token_path(home)
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy\n", encoding="utf-8")
    vault.purge_all(home)
    assert not vault.vault_path(home).is_file()
    assert not legacy.is_file()


def test_install_status_line_never_contains_token(tmp_path: Path) -> None:
    home = tmp_path / "home"
    secret = "9999999999:ZZZZzzzzzzzzzzzz"
    vault.save_token(secret, home)
    line = vault.install_status_line(home)
    assert secret not in line
    assert "kept existing connection" in line


def test_install_script_does_not_print_manual_token_backup() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    text = (root / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert "Optional: keep bot token" not in text
    assert "Telegram: kept existing connection" in text or "hearth_telegram_install_status" in text


def test_uninstall_supports_purge_flag() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    text = (root / "scripts/uninstall-dev.sh").read_text(encoding="utf-8")
    assert "--purge" in text
    assert "HEARTH_UNINSTALL_PURGE" in text
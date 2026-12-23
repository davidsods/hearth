"""Secure on-disk Telegram bot token vault (0600 file under Application Support).

Used by install-dev.sh / uninstall-dev.sh — never log or print the token.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path

ENV_VAR = "HEARTH_TELEGRAM_BOT_TOKEN"
LEGACY_REL = Path(".hearth/telegram-bot-token")
SECRETS_DIR_NAME = "secrets"
VAULT_FILENAME = "telegram-bot-token"


def app_support_dir(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / "Library/Application Support/Hearth"


def vault_path(home: Path | None = None) -> Path:
    return app_support_dir(home) / SECRETS_DIR_NAME / VAULT_FILENAME


def legacy_token_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / LEGACY_REL


def env_file_path(home: Path | None = None) -> Path:
    return app_support_dir(home) / ".env"


def _guarded_text(path: Path) -> str:
    """Read a token file; in a research-fixture lane refuse a symlink swapped in after the check."""
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import fixture_read_text

        return fixture_read_text(Path(path), label="Telegram token file")
    return Path(path).read_text(encoding="utf-8")


def extract_token_from_env_file(path: Path) -> str | None:
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import recheck_research_fixture_path

        recheck_research_fixture_path(Path(path), label="Telegram token file")
    if not path.is_file():
        return None
    for line in _guarded_text(path).splitlines():
        trimmed = line.strip()
        if not trimmed.startswith(f"{ENV_VAR}="):
            continue
        value = trimmed.split("=", 1)[1].strip()
        if value:
            return value
    return None


def read_token_file(path: Path) -> str | None:
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import recheck_research_fixture_path

        recheck_research_fixture_path(Path(path), label="Telegram token file")
    if not path.is_file():
        return None
    raw = _guarded_text(path).strip()
    return raw or None


def _chmod_secure(path: Path) -> None:
    parent = path.parent
    if parent.is_dir():
        parent.chmod(stat.S_IRWXU)  # 0700
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0600


def save_token(token: str, home: Path | None = None) -> Path:
    cleaned = token.strip()
    if not cleaned:
        raise ValueError("empty token")
    dest = vault_path(home)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(cleaned + "\n", encoding="utf-8")
    _chmod_secure(dest)
    return dest


def delete_vault(home: Path | None = None) -> None:
    path = vault_path(home)
    if path.is_file():
        path.unlink()
    secrets = path.parent
    if secrets.is_dir() and not any(secrets.iterdir()):
        secrets.rmdir()


def delete_legacy(home: Path | None = None) -> None:
    path = legacy_token_path(home)
    if path.is_file():
        path.unlink()
    legacy_dir = path.parent
    if legacy_dir.is_dir() and not any(legacy_dir.iterdir()):
        try:
            legacy_dir.rmdir()
        except OSError:
            pass


def find_token_in_sources(home: Path | None = None) -> str | None:
    home_path = home if home is not None else Path.home()
    for candidate in (
        read_token_file(vault_path(home_path)),
        read_token_file(legacy_token_path(home_path)),
        extract_token_from_env_file(env_file_path(home_path)),
    ):
        if candidate:
            return candidate
    return None


def migrate_sources_to_vault(home: Path | None = None) -> bool:
    """Copy token from vault, legacy file, or .env into the vault if missing."""
    home_path = home if home is not None else Path.home()
    existing = read_token_file(vault_path(home_path))
    if existing:
        return False
    token = find_token_in_sources(home_path)
    if not token:
        return False
    save_token(token, home_path)
    return True


def restore_env_from_vault(home: Path | None = None) -> str:
    """Ensure .env contains HEARTH_TELEGRAM_BOT_TOKEN when vault has a token."""
    home_path = home if home is not None else Path.home()
    token = read_token_file(vault_path(home_path))
    if not token:
        return "none"
    env_path = env_file_path(home_path)
    current = extract_token_from_env_file(env_path)
    if current == token:
        return "already"
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = False
    out: list[str] = []
    for line in lines:
        if line.strip().startswith(f"{ENV_VAR}="):
            out.append(f"{ENV_VAR}={token}")
            updated = True
        else:
            out.append(line)
    if not updated:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{ENV_VAR}={token}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    os.chmod(env_path, stat.S_IRUSR | stat.S_IWUSR)
    return "restored"


def token_configured(home: Path | None = None) -> bool:
    return find_token_in_sources(home) is not None


def install_status_line(home: Path | None = None) -> str:
    if token_configured(home):
        return "Telegram: kept existing connection"
    return "Telegram: not configured yet (paste token in Welcome)"


def purge_all(home: Path | None = None) -> None:
    delete_vault(home)
    delete_legacy(home)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hearth Telegram token vault (no secrets on stdout).")
    parser.add_argument(
        "command",
        choices=("migrate", "restore-env", "purge", "present", "status-line"),
    )
    args = parser.parse_args(argv)
    if args.command == "migrate":
        migrate_sources_to_vault()
        return 0
    if args.command == "restore-env":
        restore_env_from_vault()
        return 0
    if args.command == "purge":
        purge_all()
        return 0
    if args.command == "present":
        return 0 if token_configured() else 1
    if args.command == "status-line":
        print(install_status_line())
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
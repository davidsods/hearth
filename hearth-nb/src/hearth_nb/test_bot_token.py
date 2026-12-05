"""Load the dedicated round-trip test bot token (never the production vault)."""

from __future__ import annotations

from pathlib import Path

from hearth_nb.telegram_token_vault import (
    ENV_VAR,
    SECRETS_DIR_NAME,
    VAULT_FILENAME,
    extract_token_from_env_file,
    read_token_file,
)

TEST_BOT_ENV_REL = Path(".hearth/test-bot.env")
NB_TEST_STATE_REL = Path(".hearth/nb-test")


def nb_test_state_dir(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / NB_TEST_STATE_REL


def test_bot_env_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / TEST_BOT_ENV_REL


def test_bot_vault_path(home: Path | None = None) -> Path:
    return nb_test_state_dir(home) / SECRETS_DIR_NAME / VAULT_FILENAME


def find_test_bot_token(home: Path | None = None) -> str | None:
    """Test sources only: ``~/.hearth/nb-test/secrets`` then ``~/.hearth/test-bot.env``."""
    home_path = home if home is not None else Path.home()
    for candidate in (
        read_token_file(test_bot_vault_path(home_path)),
        extract_token_from_env_file(test_bot_env_path(home_path)),
    ):
        if candidate:
            return candidate
    return None


def require_test_bot_token(home: Path | None = None) -> str:
    token = find_test_bot_token(home)
    if not token:
        raise RuntimeError(
            "No test bot token on this Mac. Set "
            f"{ENV_VAR} in {TEST_BOT_ENV_REL} (mode 0600) or install the nb-test vault under "
            f"{NB_TEST_STATE_REL}/secrets/. Production tokens are never read."
        )
    return token
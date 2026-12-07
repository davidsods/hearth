"""Classify Telegram bot token storage by path identity (never log token values)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from hearth_nb.telegram_token_vault import (
    ENV_VAR,
    env_file_path,
    legacy_token_path,
    vault_path,
)
from hearth_nb.test_bot_token import test_bot_env_path, test_bot_vault_path

PRODUCTION_VAULT_ID = "app-support-secrets-vault"
PRODUCTION_LEGACY_ID = "home-hearth-telegram-bot-token"
PRODUCTION_ENV_FILE_ID = "app-support-dotenv"
TEST_NB_VAULT_ID = "nb-test-secrets-vault"
TEST_BOT_ENV_ID = "home-hearth-test-bot-env"
PROCESS_ENV_ID = "process-env-HEARTH_TELEGRAM_BOT_TOKEN"


class TokenSourceKind(StrEnum):
    PRODUCTION = "production"
    TEST = "test"


@dataclass(frozen=True)
class TokenSourceRef:
    kind: TokenSourceKind
    identifier: str

    def __str__(self) -> str:
        return self.identifier


def _token_file_configured(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _env_file_has_token_key(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            trimmed = line.strip()
            if not trimmed.startswith(f"{ENV_VAR}="):
                continue
            value = trimmed.split("=", 1)[1].strip()
            return bool(value)
    except OSError:
        return False
    return False


def _process_env_has_token() -> bool:
    raw = os.environ.get(ENV_VAR, "")
    return bool(raw.strip())


def locate_production_token_source(home: Path | None = None) -> TokenSourceRef | None:
    """Same precedence as Hearth.app / legacy daemon (vault, legacy file, .env)."""
    home_path = home if home is not None else Path.home()
    if _token_file_configured(vault_path(home_path)):
        return TokenSourceRef(TokenSourceKind.PRODUCTION, PRODUCTION_VAULT_ID)
    if _token_file_configured(legacy_token_path(home_path)):
        return TokenSourceRef(TokenSourceKind.PRODUCTION, PRODUCTION_LEGACY_ID)
    if _env_file_has_token_key(env_file_path(home_path)):
        return TokenSourceRef(TokenSourceKind.PRODUCTION, PRODUCTION_ENV_FILE_ID)
    if _process_env_has_token():
        return TokenSourceRef(TokenSourceKind.PRODUCTION, PROCESS_ENV_ID)
    return None


def locate_test_token_source(home: Path | None = None) -> TokenSourceRef | None:
    """Round-trip / dev test bot only (never Application Support production vault)."""
    home_path = home if home is not None else Path.home()
    if _token_file_configured(test_bot_vault_path(home_path)):
        return TokenSourceRef(TokenSourceKind.TEST, TEST_NB_VAULT_ID)
    if _env_file_has_token_key(test_bot_env_path(home_path)):
        return TokenSourceRef(TokenSourceKind.TEST, TEST_BOT_ENV_ID)
    return None


def resolve_nb_telegram_token_source(home: Path | None = None) -> TokenSourceRef | None:
    """Token source hearth-nb would use (production wins over test when both exist)."""
    home_path = home if home is not None else Path.home()
    prod = locate_production_token_source(home_path)
    if prod is not None:
        return prod
    return locate_test_token_source(home_path)
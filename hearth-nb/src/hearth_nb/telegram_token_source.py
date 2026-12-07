"""Classify Telegram bot token storage by path identity (never log token values)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from hearth_nb.telegram_token_vault import (
    ENV_VAR,
    env_file_path,
    extract_token_from_env_file,
    legacy_token_path,
    read_token_file,
    vault_path,
)
from hearth_nb.test_bot_token import (
    nb_test_state_dir,
    test_bot_env_path,
    test_bot_vault_path,
)

TOKEN_FILE_ENV = "HEARTH_NB_TOKEN_FILE"
TEST_DAEMON_ENV = "HEARTH_NB_TEST_DAEMON"

PRODUCTION_VAULT_ID = "app-support-secrets-vault"
PRODUCTION_LEGACY_ID = "home-hearth-telegram-bot-token"
PRODUCTION_ENV_FILE_ID = "app-support-dotenv"
TEST_NB_VAULT_ID = "nb-test-secrets-vault"
TEST_BOT_ENV_ID = "home-hearth-test-bot-env"
EXPLICIT_TEST_TOKEN_FILE_ID = "explicit-hearth-nb-token-file"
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


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def test_daemon_mode() -> bool:
    return _truthy_env(TEST_DAEMON_ENV)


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


def _explicit_token_file_path() -> Path | None:
    raw = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _resolve_path(path: Path, home: Path) -> Path:
    expanded = path.expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    return (home / expanded).resolve()


def classify_token_file_path(path: Path, home: Path | None = None) -> TokenSourceRef:
    """Classify an on-disk token file by known production vs test locations only."""
    home_path = home if home is not None else Path.home()
    resolved = _resolve_path(path, home_path)

    test_paths = {
        test_bot_vault_path(home_path).resolve(): TEST_NB_VAULT_ID,
        test_bot_env_path(home_path).resolve(): TEST_BOT_ENV_ID,
    }
    if resolved in test_paths:
        return TokenSourceRef(TokenSourceKind.TEST, test_paths[resolved])

    try:
        resolved.relative_to(nb_test_state_dir(home_path).resolve())
    except ValueError:
        pass
    else:
        return TokenSourceRef(TokenSourceKind.TEST, TEST_NB_VAULT_ID)

    production_paths = {
        vault_path(home_path).resolve(): PRODUCTION_VAULT_ID,
        legacy_token_path(home_path).resolve(): PRODUCTION_LEGACY_ID,
    }
    if resolved in production_paths:
        return TokenSourceRef(TokenSourceKind.PRODUCTION, production_paths[resolved])

    if resolved == env_file_path(home_path).resolve():
        return TokenSourceRef(TokenSourceKind.PRODUCTION, PRODUCTION_ENV_FILE_ID)

    # Unknown paths are not test tokens. HEARTH_NB_TEST_DAEMON (including a value
    # sourced from Application Support .env) must not retarget a file. Only
    # verify_test_bot_token's getMe id + username check can accept one.
    return TokenSourceRef(TokenSourceKind.PRODUCTION, "explicit-token-file")


def explicit_token_file_needs_getme_proof(ref: TokenSourceRef) -> bool:
    """True when this ref is an arbitrary file, not a known test or production path.

    The env label HEARTH_NB_TEST_DAEMON used to mark that file as the test token.
    Acceptance is verify_test_bot_token (getMe id and username) and nothing else.
    """
    return ref.identifier in {EXPLICIT_TEST_TOKEN_FILE_ID, "explicit-token-file"}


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


def _require_explicit_token_file(home: Path) -> TokenSourceRef:
    path = _explicit_token_file_path()
    if path is None:
        raise RuntimeError("internal error: explicit token file expected")
    if not _token_file_configured(path) and not _env_file_has_token_key(path):
        raise RuntimeError(
            f"{TOKEN_FILE_ENV} points at {path.expanduser()} but that file is missing or has no "
            f"{ENV_VAR}= entry; refusing to fall back to another token source."
        )
    return classify_token_file_path(path, home)


def _resolve_test_only(home: Path, *, require_test: bool) -> TokenSourceRef | None:
    explicit = _explicit_token_file_path()
    if explicit is not None:
        return _require_explicit_token_file(home)
    ref = locate_test_token_source(home)
    if ref is not None:
        return ref
    if require_test:
        raise RuntimeError(
            "hearth-nb expected a test Telegram token source "
            f"({TEST_BOT_ENV_ID}, {TEST_NB_VAULT_ID}, or {TOKEN_FILE_ENV}) "
            "but none is configured; refusing to fall back to production sources."
        )
    return None


def resolve_nb_telegram_token_source(
    home: Path | None = None,
    *,
    cutover_enabled: bool | None = None,
) -> TokenSourceRef | None:
    """Token source this hearth-nb run will use (not merely which sources exist on disk)."""
    from hearth_nb.cutover import nb_cutover_enabled

    home_path = home if home is not None else Path.home()
    cutover = nb_cutover_enabled() if cutover_enabled is None else cutover_enabled

    if test_daemon_mode():
        return _resolve_test_only(home_path, require_test=True)

    explicit = _explicit_token_file_path()
    if explicit is not None:
        return _require_explicit_token_file(home_path)

    if cutover:
        prod = locate_production_token_source(home_path)
        if prod is not None:
            return prod
        return locate_test_token_source(home_path)

    return _resolve_test_only(home_path, require_test=False)


def load_token_for_source(ref: TokenSourceRef, home: Path | None = None) -> str:
    """Load token bytes only after the source ref was resolved and cutover-checked."""
    home_path = home if home is not None else Path.home()
    if ref.identifier == PRODUCTION_VAULT_ID:
        token = read_token_file(vault_path(home_path))
    elif ref.identifier == PRODUCTION_LEGACY_ID:
        token = read_token_file(legacy_token_path(home_path))
    elif ref.identifier == PRODUCTION_ENV_FILE_ID:
        token = extract_token_from_env_file(env_file_path(home_path))
    elif ref.identifier == PROCESS_ENV_ID:
        token = os.environ.get(ENV_VAR, "").strip() or None
    elif ref.identifier == TEST_NB_VAULT_ID:
        token = read_token_file(test_bot_vault_path(home_path))
    elif ref.identifier == TEST_BOT_ENV_ID:
        token = extract_token_from_env_file(test_bot_env_path(home_path))
    elif ref.identifier in {EXPLICIT_TEST_TOKEN_FILE_ID, "explicit-token-file"}:
        path = _explicit_token_file_path()
        if path is None:
            token = None
        elif _env_file_has_token_key(path):
            token = extract_token_from_env_file(path)
        else:
            token = read_token_file(path)
    else:
        token = None
    if not token:
        raise RuntimeError(
            f"Telegram token source {ref.identifier} was selected but could not be read."
        )
    return token
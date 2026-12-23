"""Classify Telegram bot token storage by path identity (never log token values)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

try:
    from enum import StrEnum
except ImportError:  # Python 3.9 and 3.10 have no StrEnum
    class StrEnum(str, Enum):  # type: ignore[no-redef]
        """Stand-in so the bootstrap guard can run before venv-nb exists."""

        pass

from hearth_nb.flags import keychain_data_protection_enabled
from hearth_nb.telegram_token_vault import (
    ENV_VAR,
    env_file_path,
    extract_token_from_env_file,
    legacy_token_path,
    _guarded_text,
    read_token_file,
    vault_path,
)
from hearth_nb.test_bot_token import (
    test_bot_env_path,
    test_bot_vault_path,
)

TOKEN_FILE_ENV = "HEARTH_NB_TOKEN_FILE"
TEST_DAEMON_ENV = "HEARTH_NB_TEST_DAEMON"
LAUNCH_AGENT_LABEL_ENV = "HEARTH_LAUNCH_AGENT_LABEL"
PRODUCTION_OPT_IN_ENV = "HEARTH_NB_PRODUCTION_TOKEN"
PROD_LAUNCH_AGENT_LABEL = "com.hearth.nb"

PRODUCTION_VAULT_ID = "app-support-secrets-vault"
PRODUCTION_LEGACY_ID = "home-hearth-telegram-bot-token"
PRODUCTION_ENV_FILE_ID = "app-support-dotenv"
TEST_NB_VAULT_ID = "nb-test-secrets-vault"
TEST_BOT_ENV_ID = "home-hearth-test-bot-env"
TEST_PROCESS_ENV_ID = "process-env-HEARTH_TEST_BOT_TOKEN"
TEST_KEYCHAIN_ID = "login-keychain-test-bot"
TEST_DP_KEYCHAIN_ID = "data-protection-keychain-test-bot"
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


def production_caller_opted_in() -> bool:
    """True only for the production LaunchAgent or an explicit opt-in.

    Cutover alone is not enough. ``com.hearth.nb-test`` and any process that
    does not set ``HEARTH_LAUNCH_AGENT_LABEL`` to ``com.hearth.nb`` stay on
    test tokens. A missing label is not treated as the production label.
    ``HEARTH_NB_PRODUCTION_TOKEN`` is the explicit opt-in and must not be
    taken from Application Support ``.env``.
    """
    label = os.environ.get(LAUNCH_AGENT_LABEL_ENV, "").strip()
    if label == PROD_LAUNCH_AGENT_LABEL:
        return True
    return _truthy_env(PRODUCTION_OPT_IN_ENV)


def _token_file_configured(path: Path) -> bool:
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import recheck_research_fixture_path

        recheck_research_fixture_path(path, label="Telegram token file")
    if not path.is_file():
        return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _env_file_has_token_key(path: Path) -> bool:
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import recheck_research_fixture_path

        recheck_research_fixture_path(path, label="Telegram token file")
    if not path.is_file():
        return False
    try:
        for line in _guarded_text(path).splitlines():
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


def _keychain_has_test_token() -> bool:
    """True when the selected allowed test bot has a keychain item.

    The token value is not returned and must not be logged. ``getMe`` still
    has to accept it before use.
    """
    from hearth_nb import test_bot_token as tokens

    try:
        selected = tokens._selected_bot(None)
    except ValueError:
        return False
    if not selected:
        return False
    return bool(tokens.read_keychain_token(selected))


def locate_test_token_source(home: Path | None = None) -> TokenSourceRef | None:
    """Round-trip / dev test bot only (never Application Support production vault).

    Data-protection mode uses the selected bot's Keychain item. Legacy mode
    checks files, ``HEARTH_TEST_BOT_TOKEN``, then the login Keychain. Both
    modes require ``verify_test_bot_token`` before use.
    """
    from hearth_nb.test_bot_token import TOKEN_ENV_VAR as TEST_TOKEN_ENV_VAR

    if keychain_data_protection_enabled():
        return TokenSourceRef(TokenSourceKind.TEST, TEST_DP_KEYCHAIN_ID) if _keychain_has_test_token() else None
    home_path = home if home is not None else Path.home()
    if _token_file_configured(test_bot_vault_path(home_path)):
        return TokenSourceRef(TokenSourceKind.TEST, TEST_NB_VAULT_ID)
    if _env_file_has_token_key(test_bot_env_path(home_path)):
        return TokenSourceRef(TokenSourceKind.TEST, TEST_BOT_ENV_ID)
    if os.environ.get(TEST_TOKEN_ENV_VAR, "").strip():
        return TokenSourceRef(TokenSourceKind.TEST, TEST_PROCESS_ENV_ID)
    if _keychain_has_test_token():
        return TokenSourceRef(TokenSourceKind.TEST, TEST_KEYCHAIN_ID)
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
    if explicit is not None and not keychain_data_protection_enabled():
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
    # HEA-330: contain fixture runtime paths before any token file is read.
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import check_research_fixture_before_token_lookup

        check_research_fixture_before_token_lookup()
    from hearth_nb.cutover import nb_cutover_enabled

    home_path = home if home is not None else Path.home()
    cutover = nb_cutover_enabled() if cutover_enabled is None else cutover_enabled

    explicit = _explicit_token_file_path()
    if explicit is not None:
        if keychain_data_protection_enabled() and (
            test_daemon_mode()
            or classify_token_file_path(explicit, home_path).identifier
            not in {PRODUCTION_VAULT_ID, PRODUCTION_LEGACY_ID, PRODUCTION_ENV_FILE_ID}
        ):
            return _resolve_test_only(home_path, require_test=test_daemon_mode() or cutover)
        ref = _require_explicit_token_file(home_path)
        # Unknown files stay on the getMe path. Known production paths do not.
        if (
            ref.kind == TokenSourceKind.PRODUCTION
            and not explicit_token_file_needs_getme_proof(ref)
            and not production_caller_opted_in()
        ):
            raise RuntimeError(
                "hearth-nb refuses the production Telegram token unless this process is "
                f"LaunchAgent {PROD_LAUNCH_AGENT_LABEL} or {PRODUCTION_OPT_IN_ENV} is set."
            )
        return ref

    # An old com.hearth.nb-test plist may lack HEARTH_NB_TEST_DAEMON. Absence of
    # the production label and the explicit opt-in stays test-only.
    if test_daemon_mode() or not production_caller_opted_in():
        ref = _resolve_test_only(home_path, require_test=test_daemon_mode())
        if ref is None and cutover and not test_daemon_mode():
            raise RuntimeError(
                "hearth-nb refuses the production Telegram token unless this process is "
                f"LaunchAgent {PROD_LAUNCH_AGENT_LABEL} or {PRODUCTION_OPT_IN_ENV} is set. "
                "Configure a test bot under ~/.hearth/test-bot.env."
            )
        return ref

    if cutover:
        prod = locate_production_token_source(home_path)
        if prod is not None:
            return prod
        return locate_test_token_source(home_path)

    return _resolve_test_only(home_path, require_test=False)


def load_token_for_source(ref: TokenSourceRef, home: Path | None = None) -> str:
    """Load token bytes only after the source ref was resolved and cutover-checked."""
    if keychain_data_protection_enabled() and ref.identifier not in {
        TEST_DP_KEYCHAIN_ID, PRODUCTION_VAULT_ID, PRODUCTION_LEGACY_ID, PRODUCTION_ENV_FILE_ID, PROCESS_ENV_ID,
    }:
        raise RuntimeError("Test Telegram tokens require the data-protection Keychain.")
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
    elif ref.identifier == TEST_PROCESS_ENV_ID:
        from hearth_nb.test_bot_token import TOKEN_ENV_VAR as TEST_TOKEN_ENV_VAR

        token = os.environ.get(TEST_TOKEN_ENV_VAR, "").strip() or None
    elif ref.identifier in {TEST_KEYCHAIN_ID, TEST_DP_KEYCHAIN_ID}:
        from hearth_nb import test_bot_token as tokens

        try:
            selected = tokens._selected_bot(None)
        except ValueError:
            selected = None
        token = tokens.read_keychain_token(selected) if selected else None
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

"""Load a dedicated round-trip test bot token (never the production vault).

Legacy sources, first match wins:

1. ``~/.hearth/nb-test/secrets`` vault
2. ``~/.hearth/test-bot.env``
3. ``HEARTH_TEST_BOT_TOKEN`` (optional)
4. the login keychain, service = bot username, only when ``HEARTH_TEST_BOT_USERNAME``
   (or ``bot=``) selects one of the allowed test bots (optional)

With data protection enabled, only the selected bot's DP Keychain item is used.

``require_test_bot_token`` then asks Telegram ``getMe`` and refuses any token whose numeric
bot id is not configured. Tokens are never logged or put in an error.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path

from hearth_nb.flags import keychain_data_protection_enabled
from hearth_nb.keychain import get_secret
from hearth_nb.keychain.types import TELEGRAM_BOT_TOKEN_ACCOUNT, TELEGRAM_TEST_BOT_SERVICES
from hearth_nb.telegram_token_vault import (
    ENV_VAR,
    SECRETS_DIR_NAME,
    VAULT_FILENAME,
    extract_token_from_env_file,
    read_token_file,
)

TEST_BOT_ENV_REL = Path(".hearth/test-bot.env")
NB_TEST_STATE_REL = Path(".hearth/nb-test")

TOKEN_ENV_VAR = "HEARTH_TEST_BOT_TOKEN"
BOT_ENV_VAR = "HEARTH_TEST_BOT_USERNAME"

# Mirrored in ``hearth_daemon.roundtrip_daemon`` (a parity test compares them).
# Numeric ids are public, not secrets. ``None`` means "not configured" and is refused; set
# the id here or in HEARTH_ALLOWED_TEST_BOT_IDS="id:username,...".
ALLOWED_TEST_BOTS: dict[str, int | None] = dict.fromkeys(TELEGRAM_TEST_BOT_SERVICES)
ALLOWED_IDS_ENV_VAR = "HEARTH_ALLOWED_TEST_BOT_IDS"


def normalize_bot_username(bot: str) -> str:
    return bot.strip().lstrip("@").lower()


def _allowed_username(bot: str) -> str:
    name = normalize_bot_username(bot)
    if name not in ALLOWED_TEST_BOTS:
        raise ValueError(
            f"Refusing that bot name; only these test bots are allowed: {', '.join(ALLOWED_TEST_BOTS)}."
        )
    return name


def allowed_test_bot_ids() -> dict[int, str]:
    """Configured numeric id -> username. The env var fills gaps; it cannot change a set id."""
    ids = dict(ALLOWED_TEST_BOTS)
    bad = False
    for entry in os.environ.get(ALLOWED_IDS_ENV_VAR, "").split(","):
        if not entry.strip():
            continue
        raw_id, _, raw_name = entry.partition(":")
        name = normalize_bot_username(raw_name)
        bot_id = int(raw_id) if re.fullmatch(r"\s*[0-9]{1,19}\s*", raw_id) else 0
        if bot_id <= 0 or name not in ids or ids[name] not in (None, bot_id):
            bad = True
            break
        ids[name] = bot_id
    configured = {bot_id: name for name, bot_id in ids.items() if bot_id is not None}
    if bad or len(configured) != sum(bot_id is not None for bot_id in ids.values()):
        raise ValueError(
            f"{ALLOWED_IDS_ENV_VAR} must be id:username pairs, one id per allowed test bot. "
            "The value was not printed."
        )
    return configured


def nb_test_state_dir(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / NB_TEST_STATE_REL


def test_bot_env_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / TEST_BOT_ENV_REL


def test_bot_vault_path(home: Path | None = None) -> Path:
    return nb_test_state_dir(home) / SECRETS_DIR_NAME / VAULT_FILENAME


def read_keychain_token(service: str) -> str | None:
    """Read one allowed test bot's token; other service names never reach ``security``."""
    name = _allowed_username(service)
    if keychain_data_protection_enabled():
        return (get_secret(name, TELEGRAM_BOT_TOKEN_ACCOUNT) or "").strip() or None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", name, "-w"],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def _selected_bot(bot: str | None) -> str | None:
    raw = bot or os.environ.get(BOT_ENV_VAR, "").strip()
    return _allowed_username(raw) if raw else None


def find_test_bot_token(home: Path | None = None, *, bot: str | None = None) -> str | None:
    """First token from the test-only sources in the module docstring (not yet verified)."""
    home_path = home if home is not None else Path.home()
    selected = _selected_bot(bot)
    if keychain_data_protection_enabled():
        return read_keychain_token(selected) if selected else None
    return (
        read_token_file(test_bot_vault_path(home_path))
        or extract_token_from_env_file(test_bot_env_path(home_path))
        or os.environ.get(TOKEN_ENV_VAR, "").strip()
        or (read_keychain_token(selected) if selected else None)
        or None
    )


def _fetch_get_me(token: str) -> object:
    # urllib, not httpx: httpx logs request URLs, and this URL contains the token.
    from hearth_nb.egress_enforce import channel_enforce_context
    from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS

    with channel_enforce_context("telegram", declared_hosts=TELEGRAM_API_HOSTS):
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=10) as resp:
            return json.loads(resp.read())


def verify_test_bot_token(token: str, *, bot: str | None = None) -> str:
    """Return the test bot this token belongs to, judged by ``getMe`` id and username."""
    selected = _selected_bot(bot)
    allowed = allowed_test_bot_ids()
    if not allowed:
        raise RuntimeError(
            f"No test bot ids are configured, so no token can be verified. Set {ALLOWED_IDS_ENV_VAR}."
        )
    try:
        payload = _fetch_get_me(token)
    except Exception:  # the error text can contain the token URL; drop it entirely
        payload = None
    result = payload.get("result") if isinstance(payload, dict) and payload.get("ok") is True else None
    if not isinstance(result, dict):
        raise RuntimeError("Telegram getMe did not confirm the test bot token. Refusing to use it.")
    bot_id = result.get("id")
    if type(bot_id) is not int or bot_id not in allowed:
        raise RuntimeError("This token's bot id is not an allowed test bot. Refusing to use it.")
    reported = result.get("username")
    if not isinstance(reported, str) or normalize_bot_username(reported) != allowed[bot_id]:
        raise RuntimeError(
            "This token's bot username does not match the allowed test bot. Refusing to use it."
        )
    if selected and allowed[bot_id] != selected:
        raise RuntimeError(f"The token found is for @{allowed[bot_id]}, not the selected @{selected}.")
    return allowed[bot_id]


def require_test_bot_token(home: Path | None = None, *, bot: str | None = None) -> str:
    token = find_test_bot_token(home, bot=bot)
    if not token:
        if keychain_data_protection_enabled():
            raise RuntimeError(f"Set {BOT_ENV_VAR} to a test bot with a data-protection Keychain item.")
        raise RuntimeError(
            "No test bot token on this Mac. Set "
            f"{ENV_VAR} in {TEST_BOT_ENV_REL} (mode 0600), install the nb-test vault under "
            f"{NB_TEST_STATE_REL}/secrets/, set {TOKEN_ENV_VAR}, or set {BOT_ENV_VAR} to read "
            "that bot's keychain item. Production tokens are never read."
        )
    verify_test_bot_token(token, bot=bot)
    return token

"""Round-trip harness bot allowlist for every hearth-nb test bot, without touching the frozen hearth_daemon.

hearth_daemon.roundtrip_daemon.ALLOWED_TEST_BOTS is frozen (hearth-nb cutover) and lists only the first three test bots. The harness
(telegram_roundtrip, telegram_soak) used its checks, which refuse the extra rtpool lanes (hearth_test_3..9_davidsods_bot). These
equivalents read hearth_nb.test_bot_token.ALLOWED_TEST_BOTS (the source of truth) and keep the daemon's wording and rules: a name must
be on the list, an id must be pinned in the list or in HEARTH_ALLOWED_TEST_BOT_IDS (None = refused), and Telegram's username must match.
"""

from __future__ import annotations

import os
import re

from hearth_daemon import roundtrip_daemon as _daemon
from hearth_daemon.roundtrip_daemon import ALLOWED_IDS_ENV_VAR, ALLOWED_TEST_BOT_USERNAME, normalize_bot_username

try:
    from hearth_nb import test_bot_token as _nb
except ImportError:  # harness run without hearth-nb on the path: keep the daemon's original three bots
    _nb = None


def _table() -> dict[str, int | None]:
    return _nb.ALLOWED_TEST_BOTS if _nb is not None else _daemon.ALLOWED_TEST_BOTS


def assert_allowed_roundtrip_bot(bot: str) -> str:
    """Return the bot string with a leading @; refuse production or unknown bots."""
    cleaned = bot.strip()
    if not cleaned:
        return f"@{ALLOWED_TEST_BOT_USERNAME}"
    name = normalize_bot_username(cleaned)
    table = _table()
    if name not in table:
        allowed = ", ".join(f"@{item}" for item in table)
        raise ValueError(f"Round-trip harness only allows {allowed}; refusing to send messages to another bot.")
    return f"@{name}"


def allowed_test_bot_ids() -> dict[int, str]:
    """Configured numeric id -> username. The env var fills gaps; it cannot change a set id."""
    ids = dict(_table())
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
            f"{ALLOWED_IDS_ENV_VAR} must be id:username pairs, one id per allowed test bot. The value was not printed."
        )
    return configured


def assert_allowed_test_bot_id(bot_id: object, username: object = None) -> str:
    """Return the configured username for a numeric bot id; refuse every other id (and a Telegram name that does not match)."""
    allowed = allowed_test_bot_ids()
    if type(bot_id) is not int or bot_id not in allowed:
        raise ValueError(
            f"That bot id is not an allowed test bot (ids come from {ALLOWED_IDS_ENV_VAR} or ALLOWED_TEST_BOTS)."
        )
    name = allowed[bot_id]
    if not isinstance(username, str) or normalize_bot_username(username) != name:
        raise ValueError("That bot username does not match the allowed test bot for this id.")
    return name

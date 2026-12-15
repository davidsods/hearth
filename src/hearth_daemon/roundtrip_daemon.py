"""LaunchAgent helpers for Telethon round trips (test daemons only).

Never touches ``com.hearth.daemon`` (production).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

TARGET_OLD = "old"
TARGET_NB = "nb"
VALID_TARGETS = frozenset({TARGET_OLD, TARGET_NB})

LABEL_PRODUCTION = "com.hearth.daemon"
LABEL_DAEMON_TEST = "com.hearth.daemon-test"
LABEL_NB_TEST = "com.hearth.nb-test"

# Mirrored in ``hearth_nb.test_bot_token`` (a parity test compares them).
# Numeric ids are public, not secrets. ``None`` means "not configured" and is refused; set
# the id here or in HEARTH_ALLOWED_TEST_BOT_IDS="id:username,...".
ALLOWED_TEST_BOTS: dict[str, int | None] = {
    "hearth_test_davidsods_bot": None,
    "hearth_test_1_davidsods_bot": None,
    "hearth_test_2_davidsods_bot": None,
    "hearth_test_3_davidsods_bot": None,
    "hearth_test_4_davidsods_bot": None,
    "hearth_test_5_davidsods_bot": None,
    "hearth_test_6_davidsods_bot": None,
    "hearth_test_7_davidsods_bot": None,
    "hearth_test_8_davidsods_bot": None,
    "hearth_test_9_davidsods_bot": None,
}
ALLOWED_IDS_ENV_VAR = "HEARTH_ALLOWED_TEST_BOT_IDS"
ALLOWED_TEST_BOT_USERNAME = "hearth_test_davidsods_bot"  # default for --bot


def normalize_target(raw: str) -> str:
    text = (raw or TARGET_OLD).strip().lower()
    if text not in VALID_TARGETS:
        raise ValueError(f"target must be 'old' or 'nb', not {raw!r}")
    return text


def normalize_bot_username(bot: str) -> str:
    return bot.strip().lstrip("@").lower()


def assert_allowed_roundtrip_bot(bot: str) -> str:
    """Return the bot string with a leading @; refuse production or unknown bots."""
    cleaned = bot.strip()
    if not cleaned:
        return f"@{ALLOWED_TEST_BOT_USERNAME}"
    name = normalize_bot_username(cleaned)
    if name not in ALLOWED_TEST_BOTS:
        allowed = ", ".join(f"@{item}" for item in ALLOWED_TEST_BOTS)
        raise ValueError(
            f"Round-trip harness only allows {allowed}; "
            "refusing to send messages to another bot."
        )
    return f"@{name}"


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


def assert_allowed_test_bot_id(bot_id: object, username: object = None) -> str:
    """Return the configured username for a numeric bot id; refuse every other id.

    ``username`` is the Telegram-reported name (not the caller-supplied @bot). It must
    normalize to the allowlist name for that id, so an env mapping of a prod id onto a
    test username cannot pass when Telegram reports a different name.
    """
    allowed = allowed_test_bot_ids()
    if type(bot_id) is not int or bot_id not in allowed:
        raise ValueError(
            f"That bot id is not an allowed test bot (ids come from {ALLOWED_IDS_ENV_VAR} "
            "or ALLOWED_TEST_BOTS)."
        )
    name = allowed[bot_id]
    if not isinstance(username, str) or normalize_bot_username(username) != name:
        raise ValueError("That bot username does not match the allowed test bot for this id.")
    return name


def label_for_target(target: str) -> str:
    normalized = normalize_target(target)
    return LABEL_NB_TEST if normalized == TARGET_NB else LABEL_DAEMON_TEST


def peer_label_for_target(target: str) -> str:
    normalized = normalize_target(target)
    return LABEL_DAEMON_TEST if normalized == TARGET_NB else LABEL_NB_TEST


def state_dir_for_target(target: str) -> Path:
    normalized = normalize_target(target)
    base = Path.home() / ".hearth"
    return base / "nb-test" if normalized == TARGET_NB else base / "daemon-test"


def default_traces_db_for_target(target: str) -> Path:
    data_dir = os.environ.get("HEARTH_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir).expanduser() / "traces.db"
    return state_dir_for_target(target) / "data" / "traces.db"


def _gui_service(label: str) -> str:
    return f"gui/{os.getuid()}/{label}"


def _launchctl_available() -> bool:
    if os.environ.get("HEARTH_ROUNDTRIP_NO_LAUNCHCTL") == "1":
        return False
    return sys.platform == "darwin" and shutil.which("launchctl") is not None


def _bootout(label: str) -> None:
    if label == LABEL_PRODUCTION:
        raise RuntimeError("refusing to bootout production LaunchAgent")
    subprocess.run(
        ["/bin/launchctl", "bootout", _gui_service(label)],
        check=False,
        capture_output=True,
        text=True,
    )


def _kickstart(label: str) -> None:
    if label == LABEL_PRODUCTION:
        raise RuntimeError("refusing to kickstart production LaunchAgent")
    subprocess.run(
        ["/bin/launchctl", "kickstart", "-k", _gui_service(label)],
        check=False,
        capture_output=True,
        text=True,
    )


def prepare_roundtrip_target(target: str) -> None:
    """Stop the other test daemon, then kickstart the requested test LaunchAgent."""
    if not _launchctl_available():
        return
    active = label_for_target(target)
    other = peer_label_for_target(target)
    _bootout(other)
    _kickstart(active)

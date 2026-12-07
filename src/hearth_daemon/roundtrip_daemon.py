"""LaunchAgent helpers for Telethon round trips (test daemons only).

Never touches ``com.hearth.daemon`` (production).
"""

from __future__ import annotations

import os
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

ALLOWED_TEST_BOT_USERNAME = "hearth_test_davidsods_bot"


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
    if name != ALLOWED_TEST_BOT_USERNAME:
        raise ValueError(
            f"Round-trip harness only allows @{ALLOWED_TEST_BOT_USERNAME}; "
            "refusing to send messages to another bot."
        )
    return f"@{ALLOWED_TEST_BOT_USERNAME}"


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
    state_dir = state_dir_for_target(target)
    if normalize_target(target) == TARGET_NB:
        return state_dir / "traces.db"
    return state_dir / "data" / "traces.db"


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

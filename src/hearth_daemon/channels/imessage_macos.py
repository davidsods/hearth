"""macOS-only iMessage helpers (AppleScript send; inbox file from Hearth.app bridge)."""

from __future__ import annotations

import json
import logging
import platform
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def is_macos() -> bool:
    return platform.system() == "Darwin"


def send_imessage_applescript(recipient: str, text: str) -> bool:
    """
    Send an iMessage via Messages.app AppleScript automation.

    Requires Automation permission for Messages.app (System Settings → Privacy).
    Apple does not provide a supported third-party iMessage API; this is a
    best-effort Mac-native path documented in docs/imessage.md.
    """
    if not is_macos():
        return False

    safe_recipient = recipient.replace("\\", "\\\\").replace('"', '\\"')
    safe_text = text.replace("\\", "\\\\").replace('"', '\\"')
    script = f'''
tell application "Messages"
    set targetService to 1st account whose service type = iMessage
    set targetBuddy to participant "{safe_recipient}" of targetService
    send "{safe_text}" to targetBuddy
end tell
'''
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            logger.warning(
                "iMessage AppleScript failed rc=%s stderr=%s",
                proc.returncode,
                proc.stderr.strip(),
            )
            return False
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("iMessage AppleScript error: %s", exc)
        return False


def read_inbox_jsonl(path: Path, *, after_line: int) -> tuple[list[dict[str, str]], int]:
    """
    Read new lines from a JSONL inbox file maintained by the Mac app bridge.

    Each line: {"sender_id": "+1...", "text": "...", "display_name": "..."}
    """
    if not path.is_file():
        return [], after_line

    messages: list[dict[str, str]] = []
    line_no = 0
    with path.open(encoding="utf-8") as handle:
        for raw in handle:
            line_no += 1
            if line_no <= after_line:
                continue
            raw = raw.strip()
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("Skipping invalid iMessage inbox line %d", line_no)
                continue
            if isinstance(payload, dict) and payload.get("sender_id") and payload.get("text"):
                messages.append(
                    {
                        "sender_id": str(payload["sender_id"]),
                        "text": str(payload["text"]),
                        "display_name": str(payload.get("display_name") or ""),
                    }
                )
    return messages, line_no
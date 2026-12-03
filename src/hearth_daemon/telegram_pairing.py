"""One-time Telegram chat pairing during onboarding (deny-by-default allowlist)."""

from __future__ import annotations

import json
import logging
import re
import secrets
import stat
import time
from pathlib import Path
from typing import Any

from hearth_daemon.config import Settings
from hearth_daemon.telegram_token_vault import app_support_dir, env_file_path

logger = logging.getLogger(__name__)

PAIRING_PENDING = "telegram-pairing-pending.json"
PAIRING_DONE = "telegram-pairing-done.json"
ENV_ALLOW_KEY = "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS"
_DEFAULT_TTL_SECONDS = 30 * 60

_START_CODE = re.compile(r"^HEARTH-[A-Z0-9]{4}$", re.IGNORECASE)


def secrets_dir(home: Path | None = None) -> Path:
    return app_support_dir(home) / "secrets"


def pending_path(home: Path | None = None) -> Path:
    return secrets_dir(home) / PAIRING_PENDING


def done_path(home: Path | None = None) -> Path:
    return secrets_dir(home) / PAIRING_DONE


def _chmod_secure(path: Path) -> None:
    parent = path.parent
    if parent.is_dir():
        parent.chmod(stat.S_IRWXU)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def read_pending(home: Path | None = None) -> dict[str, Any] | None:
    path = pending_path(home)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(payload, dict):
        return None
    expires = int(payload.get("expires_at") or 0)
    if expires and time.time() > expires:
        try:
            path.unlink()
        except OSError:
            pass
        return None
    code = str(payload.get("code") or "").strip().upper()
    if not _START_CODE.match(code):
        return None
    return payload


def write_pending(code: str, home: Path | None = None, ttl_seconds: int = _DEFAULT_TTL_SECONDS) -> Path:
    cleaned = code.strip().upper()
    if not _START_CODE.match(cleaned):
        raise ValueError("invalid pairing code shape")
    dest = pending_path(home)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "v": 1,
        "code": cleaned,
        "expires_at": int(time.time()) + ttl_seconds,
    }
    dest.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _chmod_secure(dest)
    # Remove stale done marker when starting a new pairing session.
    done = done_path(home)
    if done.is_file():
        try:
            done.unlink()
        except OSError:
            pass
    return dest


def clear_pending(home: Path | None = None) -> None:
    path = pending_path(home)
    if path.is_file():
        path.unlink()


def mark_done(home: Path | None = None) -> None:
    dest = done_path(home)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps({"v": 1, "paired": True}) + "\n", encoding="utf-8")
    _chmod_secure(dest)
    clear_pending(home)


def pairing_is_done(home: Path | None = None) -> bool:
    return done_path(home).is_file()


def parse_start_command(text: str) -> str | None:
    """Return uppercase pairing code from `/start` args, or None if not a start command."""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return None
    first, _, rest = raw.partition(" ")
    cmd = first.split("@", 1)[0].lower()
    if cmd != "/start":
        return None
    arg = rest.strip().upper()
    if not arg:
        return None
    if _START_CODE.match(arg):
        return arg
    return None


def _parse_allowlist_value(raw: str) -> list[int]:
    ids: list[int] = []
    for part in raw.split(","):
        piece = part.strip()
        if not piece:
            continue
        try:
            ids.append(int(piece))
        except ValueError:
            continue
    return ids


def _format_allowlist(ids: list[int]) -> str:
    seen: set[int] = set()
    ordered: list[int] = []
    for chat_id in ids:
        if chat_id in seen:
            continue
        seen.add(chat_id)
        ordered.append(chat_id)
    return ",".join(str(i) for i in ordered)


def read_allowlist_from_env(home: Path | None = None) -> list[int]:
    path = env_file_path(home)
    if not path.is_file():
        return []
    for line in path.read_text(encoding="utf-8").splitlines():
        trimmed = line.strip()
        if not trimmed.startswith(f"{ENV_ALLOW_KEY}="):
            continue
        value = trimmed.split("=", 1)[1].strip()
        return _parse_allowlist_value(value)
    return []


def append_chat_id_to_env(chat_id: int, home: Path | None = None) -> bool:
    """Merge chat_id into HEARTH_TELEGRAM_ALLOWED_CHAT_IDS in Application Support .env."""
    env_path = env_file_path(home)
    existing = read_allowlist_from_env(home)
    if chat_id in existing:
        return False
    merged = _format_allowlist([*existing, chat_id])
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = False
    out: list[str] = []
    for line in lines:
        if line.strip().startswith(f"{ENV_ALLOW_KEY}="):
            out.append(f"{ENV_ALLOW_KEY}={merged}")
            updated = True
        else:
            out.append(line)
    if not updated:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{ENV_ALLOW_KEY}={merged}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    env_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return True


def apply_allowlist_to_settings(settings: Settings, chat_id: int) -> None:
    current = list(settings.telegram_allowed_chat_ids)
    if chat_id not in current:
        current.append(chat_id)
    settings.telegram_allowed_chat_ids = current


def try_pair_private_start(
    *,
    chat_id: int,
    chat_type: str | None,
    message_text: str,
    settings: Settings,
    home: Path | None = None,
) -> tuple[bool, str]:
    """Attempt pairing from an inbound /start message. Returns (paired, user_reply)."""
    if (chat_type or "").lower() != "private":
        return False, ""
    code = parse_start_command(message_text)
    if not code:
        return False, ""
    pending = read_pending(home)
    if not pending:
        return False, ""
    expected = str(pending.get("code") or "").strip().upper()
    if not expected or code != expected:
        logger.warning("Telegram pairing rejected (code mismatch).")
        return False, ""
    changed = append_chat_id_to_env(chat_id, home)
    apply_allowlist_to_settings(settings, chat_id)
    mark_done(home)
    logger.info("Telegram pairing completed for a private chat.")
    if changed:
        return True, "Hearth is linked to this chat. Send a message whenever you like."
    return True, "This chat was already linked to Hearth."


def generate_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    suffix = "".join(secrets.choice(alphabet) for _ in range(4))
    return f"HEARTH-{suffix}"


def _main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Telegram pairing helpers (no secrets on stdout).")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate-code", help="Print a new HEARTH-XXXX pairing code.")
    write = sub.add_parser("write-pending", help="Write pairing-pending.json")
    write.add_argument("--code", required=True)
    write.add_argument("--ttl", type=int, default=_DEFAULT_TTL_SECONDS)
    status = sub.add_parser("status", help="Print pending|done|none")
    args = parser.parse_args(argv)
    if args.command == "generate-code":
        print(generate_code())
        return 0
    if args.command == "write-pending":
        write_pending(args.code, ttl_seconds=args.ttl)
        return 0
    if args.command == "status":
        if pairing_is_done():
            print("done")
        elif read_pending():
            print("pending")
        else:
            print("none")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
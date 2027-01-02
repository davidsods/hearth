"""Default-off Mac connection allowlist, read afresh at source boundaries."""
import json
import os
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Literal
from hearth_nb.flags import flag_env_value
from hearth_nb.settings import get_settings
FILE_DENIED = "I can't read that file. Select an available folder in Connections."
NO_CONNECTED_FOLDERS = "Connect a folder in Connections before asking Hearth to read or search local files."
MAIL_MISSING = "I can't find the selected account and mailbox. Choose a mailbox in Connections."
REMINDERS_MISSING = "Connect Apple Reminders in Connections, then ask again."
paused: ContextVar[list[str] | None] = ContextVar("scoped_check_denials", default=None)
def enabled() -> bool:
    return flag_env_value("HEARTH_NB_CONNECTION_SCOPES")
def publish_runtime() -> None:
    from hearth_nb.store.db import resolve_hearth_db_path

    settings = get_settings()
    if settings.launch_agent_label != "com.hearth.nb":
        return
    marker = settings.data_dir / "connection-scopes-runtime.json"
    with suppress(OSError):
        pending = marker.with_suffix(".tmp")
        database = str(resolve_hearth_db_path(settings.data_dir).resolve()) if enabled() else ""
        pending.write_text(json.dumps([str(os.getpid()), database] if database else []))
        pending.replace(marker)
def selection(key: str):
    with suppress(OSError, ValueError, AttributeError):
        return json.loads((get_settings().data_dir / "connection-scopes.json").read_text()).get(key)


def has_saved_connection(source: str) -> bool:
    """Whole-source choices require explicit consent, independent of the scopes flag."""
    return selection(source) is True


def reminders_connected() -> bool:
    return has_saved_connection("reminders")


def calendar_read_scope() -> str | Literal[True] | None:
    """Return a legacy calendar ID, explicit whole-Calendar access, or no read consent."""
    choice = selection("calendar")
    if choice is True and enabled() and flag_env_value("HEARTH_NB_CALENDAR_WHOLE_READ_ENABLED"):
        return True
    identifier = choice.get("id") if isinstance(choice, dict) else None
    return identifier if isinstance(identifier, str) and identifier.strip() else None


def denied(reason: str) -> str:
    if enabled() and (reasons := paused.get()) is not None:
        reasons.append(reason)
    return reason
def folders() -> list[Path]:
    roots = []
    entries = selection("folders")
    for entry in entries if isinstance(entries, list) else []:
        with suppress(KeyError, OSError, TypeError, ValueError, RuntimeError):
            path = Path(entry["path"])
            if path.resolve(strict=True) == path and path.is_dir() and os.access(path, os.R_OK | os.X_OK):
                info = path.stat()
                if (info.st_dev, info.st_ino) == (entry["device"], entry["inode"]):
                    roots.append(path)
    return roots
def permits_calendar(calendar_id: str) -> bool:
    choice = selection("calendar") if enabled() else None
    return not enabled() or (isinstance(choice, dict) and bool(calendar_id) and choice.get("id") == calendar_id)
def permits(path: Path) -> bool:
    if not enabled():
        return True
    with suppress(OSError, ValueError, RuntimeError):
        return path.resolve(strict=True) == path and any(path.is_relative_to(root) for root in folders())
    return False

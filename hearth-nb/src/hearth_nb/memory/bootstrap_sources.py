import asyncio
import os
import stat
from contextlib import suppress
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from hearth_nb import calendar_read
from hearth_nb.file_read_turn import _opened_path
from hearth_nb.flags import flag_env_value
from hearth_nb.permission_check import probe_permissions
from hearth_nb.recall import _mail
from hearth_nb.settings import get_settings
from hearth_nb.tools.apple_notes import scan_apple_notes
from hearth_nb.tools.file_search import _skip_dir, path_allowed_for_read

LIMIT = 12
READER_SECONDS = 6
SOURCES = (
    ("Mail", "MAIL_READ_ENABLED", "automation_mail"), ("Calendar", "CALENDAR_READ_ENABLED", "calendars"),
    ("Contacts", "CONTACTS_ENABLED", "contacts"), ("Apple Notes", "APPLE_NOTES_ENABLED", "automation_notes"),
    ("allowed folders", "FILE_READ", None),
)

def _recent(value: str, cutoff: datetime) -> bool:
    with suppress(ValueError, TypeError):
        return datetime.fromisoformat(value) >= cutoff
    return False

def _folders(configured: str, cutoff: datetime) -> list[str] | None:
    roots = [Path(p.strip()).expanduser().resolve() for p in islice(configured.split(","), LIMIT) if p.strip()]
    todo, remaining, chunks = roots.copy(), 240, None
    deadline = monotonic() + READER_SECONDS
    while todo and remaining and len(chunks or ()) < LIMIT and monotonic() < deadline:
        folder = todo.pop()
        if path_allowed_for_read(folder, roots) != folder or _skip_dir(folder.name, folder, Path.home()):
            continue
        with suppress(OSError), os.scandir(folder) as entries:
            chunks = [] if chunks is None else chunks
            for entry in islice(entries, remaining):
                remaining -= 1
                if len(chunks) == LIMIT or monotonic() >= deadline:
                    break
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    todo.append(path)
                elif path.suffix.casefold() in {".txt", ".md", ".markdown", ".rst"}:
                    with suppress(OSError), os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
                        info = os.fstat(file.fileno())
                        actual = _opened_path(file.fileno())
                        if (stat.S_ISREG(info.st_mode) and info.st_mtime >= cutoff.timestamp()
                                and path_allowed_for_read(actual, roots) == actual
                                and os.path.samestat(info, actual.stat(follow_symlinks=False))):
                            chunks.append(f"{path.stem[:100]}\n" + file.read(2048).decode("utf-8", errors="ignore"))
    return chunks

def _read(source: str, cutoff: datetime, now: datetime, roots: str) -> list[str] | None:
    if source == "Mail":
        result = _mail(limit=LIMIT, since_hours=60 * 24)
        return None if result.issue in {"permission missing", "unavailable"} else [
            f"{row.title[:200]}\n{row.text[:400]}" for row in result.rows[:LIMIT] if _recent(row.date, cutoff)]
    if source == "Calendar":
        result = (backend.list_events(start=cutoff, end=now) if (backend := calendar_read._TEST_BACKEND) else
                  calendar_read.EventKitCalendarBackend().list_events(start=cutoff, end=now, limit=LIMIT))
        return None if result.permission != "granted" else [
            f"{e.title[:200]} ({e.start_local:%A %H:%M}) {', '.join(e.attendees[:5])[:150]}" for e in result.events[:LIMIT]]
    if source == "Contacts":
        import Contacts
        store = Contacts.CNContactStore.alloc().init()
        me, error = store.unifiedMeContactWithKeysToFetch_error_([Contacts.CNContactRelationsKey], None)
        if me is None:
            return None if error is not None else []
        return [f"{rel.value().name()} is your {rel.label().strip('_$!<>')}" for rel in islice(me.relations(), LIMIT)]
    if source == "Apple Notes":
        result = scan_apple_notes("", limit=LIMIT, modified_since=cutoff.isoformat())
        return None if "error" in result else [f"{row['title'][:150]}\n{row['snippet'][:400]}" for row in result["rows"][:LIMIT]]
    return _folders(roots, cutoff)

async def collect() -> dict[str, list[str] | None]:
    async def read(name: str):
        with suppress(Exception):
            return await asyncio.wait_for(asyncio.to_thread(_read, name, cutoff, now, roots), READER_SECONDS)

    roots = (settings := get_settings()).file_search_roots.strip()
    now = datetime.now(ZoneInfo(settings.user_timezone.strip() or "America/Los_Angeles"))
    cutoff = now - timedelta(days=60)
    enabled = {name: perm for name, flag, perm in SOURCES if flag_env_value(f"HEARTH_NB_{flag}")}
    grants = {}
    if any(enabled.values()):
        with suppress(TimeoutError):
            report = await asyncio.wait_for(asyncio.to_thread(probe_permissions), 7)
            grants = {entry.kind: entry.state for entry in report.entries}
    readers = {name: read(name) for name, perm in enabled.items() if (grants.get(perm) == "granted" if perm else roots)}
    return dict.fromkeys(name for name, _, _ in SOURCES) | dict(zip(readers, await asyncio.gather(*readers.values())))

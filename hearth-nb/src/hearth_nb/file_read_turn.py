"""HEA-52: open, read and summarize a local file by name (``HEARTH_NB_FILE_READ``, default off).

Fixed phrasings only. A temp copy goes through the HEA-73 ingest pipeline, so the
model sees the usual untrusted excerpt with no tools. Spotlight: macOS ``mdfind``.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

from hearth_nb import connection_scopes
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.compare import compare_local_files, requested_pair
from hearth_nb.documents.extract import safe_display_name
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.limits import (
    COULD_NOT_READ,
    DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT,
    SUPPORTED_EXTENSIONS,
    TIMEOUT_REPLY,
    oversize_reply,
)
from hearth_nb.documents.prompt import DocumentView, asks_for_next_part, prepare_document_view
from hearth_nb.documents.types import InboundDocument
from hearth_nb.flags import flag_env_value
from hearth_nb.settings import get_settings
from hearth_nb.tools import file_search
from hearth_nb.tools.file_search_sanitize import sanitize_search_term

NO_FOLDERS = "I can't read files yet: no folders are allowed (set HEARTH_FILE_SEARCH_ROOTS)."
OUTSIDE = "I can't read that: it's outside the folders you allowed."
_KEY_PREFIX = "localfile-"
_COMPARE_ROOTS: ContextVar[list[Path] | None] = ContextVar("file_compare_roots", default=None)

_LEAD = r"^\s*(?:(?:please|can you|could you)\s+)?"
_VERB = r"(?P<verb>find|open|read|summari[sz]e)\s+"
# "..., open it and summarize what it says": a follow-on ask, never part of the file name.
_THEN = (
    r"(?P<then>(?:\s*,)?\s+(?:(?:and|then)\s+)?(?:open\s+it\s*,?\s+(?:and\s+)?)?"
    r"(?:summari[sz]e|tell me|show me)\s+(?:it|what(?:'s|’s| is)? in it|what it says))?"
)
_END = _THEN + r"(?:\s+for me)?\s*[?.!]*\s*$"
_EXT = "(?:" + "|".join(ext[1:] for ext in (*SUPPORTED_EXTENSIONS, ".csv")) + ")"
# Bare local opens accept a basename with a supported extension or a known
# document extension we can locate but cannot read. No URL/path syntax here;
# explicit paths keep the existing path handling and allowed-root checks.
_BARE_OPEN_FILENAME = r"[\w][\w .()'’+-]*?\.(?:" + _EXT + r"|rtf|webarchive)"
# HEA-266: a name ending in an extension (a dot, then letters/digits with at least one
# letter) is a complete filename, even with spaces or a long extension (".webarchive").
# Extensionless and dotted titles ("Q1.2026 budget", "budget.2026", "Budget.Q1") keep word
# matching.
_COMPLETE_FILENAME = re.compile(r"\.[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*(?<!\.[Qq][1-4])$")
# Checked only when no file has that exact basename: a terminal dotted version label
# ("Budget.v2") then keeps word matching, like on main.
_VERSION_LABEL = re.compile(r"\.[Vv]\d+$")
# These labels are common parts of a document title, not fallback file extensions.
# Other dotted suffixes still require an exact basename, including unknown extensions.
_DOCUMENT_STATUS_LABEL = re.compile(r"\.(?:final|draft|revised|approved)$", re.IGNORECASE)
_READABLE_FILE_SUFFIXES = frozenset((*SUPPORTED_EXTENSIONS, ".csv"))
# (pattern, explicit): explicit requests always get an answer, loose ones only on a match.
_PATTERNS = tuple(
    (re.compile(_LEAD + body, re.IGNORECASE), explicit)
    for body, explicit in (
        (_VERB + r"(?:(?:the|my|a)\s+)?(?P<local>local\s+)?(?:file|document)\s+"
         r"(?:called|named)\s+(?P<name>.+?)" + _END, True),
        (_VERB + r"(?:(?:the|my)\s+)?(?P<name>(?:~?/.+?)|(?:[\w.-]+\." + _EXT + r"))" + _END, True),
        (r"(?P<verb>open)\s+(?:(?:(?:my|the|a)\s+)?(?P<local>local\s+)?file\s+)?"
         r"(?P<name>" + _BARE_OPEN_FILENAME + r")" + _END, True),
        (r"what does\s+(?P<name>[\w.-]+\." + _EXT + r")\s+say(?:\s+about\s+.+?)?" + _END, True),
        (r"(?P<verb>find)\s+(?:my|the|a)\s+(?P<local>local\s+)?(?:file|document)\s+(?:about|on)\s+"
         r"(?:(?:the|my)\s+)?(?P<name>[\w -]+?)" + _END, True),
        (r"(?P<verb>find|open)\s+(?:my|the)\s+(?P<name>[\w -]+?)" + _END, False),
        (r"(?P<verb>read|summari[sz]e)\s+my\s+(?P<name>[\w -]+?)" + _END, False),
        (r"what does\s+my\s+(?P<name>[\w -]+?)\s+say(?:\s+about\s+.+?)?" + _END, False),
    )
)
# Path-shaped tokens (not URL paths); refuse when any resolve outside allowed folders.
_PATH_TOKEN = re.compile(
    r"file://[^\s\"'`<>]+|"
    r"(?<![\w:/.])(?:~|\.\.)(?:/[^\s\"'`<>]*)?|"
    r"(?<![\w:/.])/(?:[\w.-]+/)+[\w.-]*|"
    r"(?<![\w:/.])/[\w][\w.-]*",
    re.IGNORECASE,
)
# Incidental paths in reminders or scheduling are not live file-read asks.
_INCIDENTAL_PATH = re.compile(
    r"\b(?:remind(?:er)?|schedule[sd]?|tomorrow|next week|later)\b", re.IGNORECASE
)
_FOLLOWUP = re.compile(
    _LEAD + r"(?:(?:what does it say|does it (?:say|mention))\b.*|summari[sz]e it" + _END + ")",
    re.IGNORECASE,
)
# Loose names that belong to other Hearth features or to an already open file.
_NOT_FILES = frozenset(
    "calendar list lists reminder reminders email emails mail inbox note notes contacts messages "
    "preferences schedule file document pdf attachment".split()
)


@dataclass(frozen=True)
class FileReadTurn:
    """Either a fixed ``reply`` (no model) or a document ``view`` for the model."""

    reply: str | None = None
    view: DocumentView | None = None
    searched: bool = False  # a local file search ran (recorded in the turn trace)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.casefold()))


def _spotlight(term: str, root: Path) -> list[Path]:
    if sys.platform != "darwin":
        return []
    try:
        done = subprocess.run(
            ["/usr/bin/mdfind", "-onlyin", str(root), "-name", term],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [Path(line) for line in done.stdout.splitlines() if line]


def _find(name: str, roots: list[Path]) -> list[Path]:
    """Files under ``roots`` named like ``name``; an exact file name beats word matches."""
    wanted = _words(name)
    term = sanitize_search_term(max(wanted, key=len, default="")).lstrip("-")
    if not term:
        return []
    version_label = _VERSION_LABEL.search(name) is not None
    complete = _COMPLETE_FILENAME.search(name) is not None and not version_label
    basename = name.casefold()
    exact_basenames = None
    if complete:
        exact_basenames = {basename}
        if _DOCUMENT_STATUS_LABEL.search(name):
            exact_basenames.update(basename + suffix for suffix in _READABLE_FILE_SUFFIXES)
    candidates = [path for root in roots for path in _spotlight(term, root)]
    # Spotlight may not index a folder, so the bounded walk always runs too.
    candidates += _walk_candidates(roots, wanted, exact_basenames)
    found: dict[Path, None] = {}
    for candidate in candidates:
        path = file_search.path_allowed_for_read(candidate, roots)
        if path is None or not path.is_file() or not wanted <= _words(path.name):
            continue
        root = next(r for r in roots if path.is_relative_to(r))
        if not any(p.startswith(".") or p == "Library" for p in path.relative_to(root).parts):
            found[path] = None
    if complete or version_label:
        exact_name = sorted(p for p in found if p.name.casefold() == basename)
        if exact_name:
            return exact_name
        if exact_basenames is not None:
            # A known title label may match an exact stem and readable suffix, never a
            # fuzzy or deeper title. All other complete filenames stop at the exact miss.
            return sorted(p for p in found if p.name.casefold() in exact_basenames)
        # A version label ("Budget.v2") with no file of that exact name keeps word matching.
    exact = [p for p in found if name.casefold() in (p.name.casefold(), p.stem.casefold())]
    return sorted(exact or found)


def _walk_candidates(roots: list[Path], wanted: set[str], exact_basenames: set[str] | None) -> list[Path]:
    """Name matches from one bounded walk, for the file-read path only.

    Unlike search_files_walk, which caps content hits too, this walk collects
    exact basenames for complete or dotted titles, and word matches otherwise.
    The existing entry/time bounds, hidden/Library skips, and symlink rules apply.
    """
    fs = file_search
    stack = [root for root in roots if root.is_dir()]
    deadline = time.monotonic() + fs.WALK_MAX_WALL_SEC
    scanned = 0
    found: list[Path] = []
    while stack and scanned < fs.WALK_MAX_ENTRIES_SCANNED:
        if time.monotonic() > deadline:
            break
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > fs.WALK_MAX_ENTRIES_SCANNED or time.monotonic() > deadline:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        child = Path(entry.path)
                        if entry.is_dir(follow_symlinks=False):
                            if not (entry.name.startswith(".") or entry.name == "Library"):
                                stack.append(child)
                        elif entry.is_file(follow_symlinks=False) and (
                            entry.name.casefold() in exact_basenames
                            if exact_basenames is not None
                            else wanted <= _words(entry.name)
                        ):
                            found.append(child)
                    except OSError:
                        continue  # unreadable entry: keep scanning its siblings
        except OSError:
            continue
    return found


def _locate(
    name: str, explicit: bool, *, drafting: bool = False, roots: list[Path] | None = None,
) -> tuple[Path, list[Path]] | list[Path] | str | None:
    """The matching file with its allowed roots, a reply, or None to leave the turn alone."""
    scoped = connection_scopes.enabled()
    if roots is None:
        roots = _COMPARE_ROOTS.get()
    if roots is None:
        roots = file_search.expand_search_roots() if scoped or get_settings().file_search_roots.strip() else []
    if not roots:
        if not explicit:
            return None
        return connection_scopes.denied(connection_scopes.FILE_DENIED) if scoped else NO_FOLDERS
    if name.startswith(("/", "~")) or "/" in name:
        path = file_search.path_allowed_for_read(Path(name), roots)
        if path is None:
            return connection_scopes.denied(connection_scopes.FILE_DENIED) if scoped else OUTSIDE
        matches = [path] if path.is_file() else []
    else:
        matches = _find(name, roots)
        if drafting:
            matches = [path for path in matches if path.name.casefold() == name.casefold()]
    if len(matches) == 1:
        return matches[0], roots
    if matches:
        listed = "\n".join(f"- {path}" for path in matches[:5])
        if drafting:
            return matches[:5]
        return f"I found more than one match. Say \"open\" and the full path of one:\n{listed}"
    return f"I couldn't find a file called {name} in the folders you allowed." if explicit else None


def _path_token_bounds(text: str) -> list[tuple[int, int, str]]:
    scrubbed = re.sub(
        r"https?://\S+",
        lambda match: " " * len(match.group(0)),
        text,
        flags=re.IGNORECASE,
    )
    return [(m.start(), m.end(), m.group(0)) for m in _PATH_TOKEN.finditer(scrubbed)]


def _resolved_path_token(text: str, start: int, raw: str, roots: list[Path]) -> Path:
    """Best-effort path for ``raw``; extend through allowed roots that contain spaces."""
    cleaned = raw.rstrip(".,;:?!)\"'")
    rest = os.path.expanduser(text[start:])
    for root in roots:
        prefix = f"{root}{os.sep}"
        if " " in prefix and rest.startswith(prefix):
            tail = rest[len(prefix):].split()
            if tail:
                cleaned = prefix + tail[0]
            break
    return Path(cleaned)


def _outside_refusal(text: str) -> FileReadTurn | None:
    """Refuse a path outside the allowed folders in code, so the model never answers for it.

    Applies with every flag off too. It only refuses; nothing is opened here.
    """
    if _INCIDENTAL_PATH.search(text):
        return None
    tokens = _path_token_bounds(text)
    if not tokens:
        return None
    configured = get_settings().file_search_roots.strip()
    roots = file_search.expand_search_roots() if configured or connection_scopes.enabled() else []
    for start, _end, raw in tokens:
        candidate = _resolved_path_token(text, start, raw, roots)
        if file_search.path_allowed_for_read(candidate, roots) is not None:
            continue
        return FileReadTurn(reply=OUTSIDE)
    return None


def _opened_path(fd: int) -> Path:
    if sys.platform == "darwin":
        # F_GETPATH writes a NUL-terminated path into a MAXPATHLEN-sized buffer.
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


def _copy_local_file(path: Path, copy: Path, roots: list[Path], max_bytes: int) -> str | None:
    def open_source(name: str, flags: int) -> int:
        # Nonblocking open lets fstat reject a FIFO without waiting for a writer.
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_source) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            return COULD_NOT_READ
        # A parent directory can also be swapped. Authorize the descriptor's path.
        opened = _opened_path(source.fileno())
        if file_search.path_allowed_for_read(opened, roots) != opened:
            return OUTSIDE
        if not os.path.samestat(info, opened.stat(follow_symlinks=False)):
            return COULD_NOT_READ
        if info.st_size > max_bytes:
            return oversize_reply(max_bytes)
        with copy.open("xb") as target:
            remaining = max_bytes
            # Read one byte past the budget to distinguish EOF from an oversized file.
            while chunk := source.read(min(64 * 1024, remaining + 1)):
                if len(chunk) > remaining:
                    return oversize_reply(max_bytes)
                target.write(chunk)
                remaining -= len(chunk)
    return None


async def _load(path: Path, roots: list[Path], settings, chat_id: str) -> str | None:
    """Store a copy of ``path`` as the thread document. Returns a failure reply or None."""
    try:
        downloads = settings.data_dir / "inbound-tmp"
        downloads.mkdir(parents=True, exist_ok=True, mode=0o700)
        # This request owns the directory and its cleanup, including partial copies.
        with tempfile.TemporaryDirectory(
            prefix="hearth-file-read-", dir=downloads, ignore_cleanup_errors=True,
        ) as temp_dir:
            copy = Path(temp_dir) / path.name
            failure = await asyncio.to_thread(
                _copy_local_file, path, copy, roots, settings.document_max_bytes,
            )
            if failure is not None:
                return failure
            key = _KEY_PREFIX + hashlib.sha256(str(path).encode()).hexdigest()[:24]
            outcome = await ingest_inbound_document(
                settings,
                document_memory_store(settings.data_dir),
                chat_id,
                "",
                InboundDocument(filename=path.name, file_key=key, path=copy, mime_type=None),
                local_source=path if connection_scopes.enabled() else None,
            )
    except OSError:
        return COULD_NOT_READ
    return None if outcome.ok else outcome.user_message


def _view(user_text: str, settings, chat_id: str, *, summary: bool) -> FileReadTurn:
    view = prepare_document_view(
        document_memory_store(settings.data_dir),
        chat_id,
        "Summarize this document" if summary else user_text,
        num_ctx=settings.ollama_num_ctx,
        just_ingested=True,
        attach_already_verified=True,
    )
    if view is None:
        return FileReadTurn(reply=COULD_NOT_READ)
    return FileReadTurn(view=replace(view, user_text=user_text, summary_request=summary))


async def try_file_read_turn(user_text: str, *, settings, chat_id: str) -> FileReadTurn | None:
    """None means this is not a file-read turn.

    With the flag off, only the outside-the-allowed-folders refusal applies.
    """
    text = user_text or ""
    if not flag_env_value("HEARTH_NB_FILE_READ") or not settings.document_qa_enabled:
        return _outside_refusal(text)
    # HEA-532 opts in separately from existing local-file opens.
    compare_enabled = os.getenv("HEARTH_FILE_COMPARE", "").strip().lower() in {"1", "true", "yes", "on"}
    if compare_enabled and (pair := requested_pair(text)):
        roots = connection_scopes.folders()
        if not roots:
            return FileReadTurn(reply=connection_scopes.denied(connection_scopes.NO_CONNECTED_FOLDERS))
        timeout = settings.document_extract_timeout_sec
        if timeout <= 0:
            timeout = DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT
        # to_thread carries the turn's saved roots to both lookups in compare_local_files.
        token = _COMPARE_ROOTS.set(roots)
        try:
            reply = await asyncio.wait_for(asyncio.to_thread(compare_local_files, pair, settings), timeout)
        except TimeoutError:
            reply = TIMEOUT_REPLY
        finally:
            _COMPARE_ROOTS.reset(token)
        return FileReadTurn(reply=reply, searched=any("/" not in name for name in pair))
    if _FOLLOWUP.match(text) or asks_for_next_part(text):
        stored = document_memory_store(settings.data_dir).get_thread_document(chat_id)
        if stored is None or not stored.file_key.startswith(_KEY_PREFIX):
            return None
        return _view(text, settings, chat_id, summary="summari" in text.lower())
    for pattern, explicit in _PATTERNS:
        match = pattern.match(text)
        if match is None:
            continue
        name = match["name"].strip().strip("\"'“”")
        if not explicit:
            name = re.sub(r"\s+(?:file|document|pdf)$", "", name, flags=re.IGNORECASE)
            if len(name.split()) > 4 or _words(name) & _NOT_FILES:
                return None
        stored = document_memory_store(settings.data_dir).get_thread_document(chat_id)
        # Only a "local" right before "file"/"document" counts, not e.g. "about local files".
        asks_local = bool(match.groupdict().get("local"))
        if (
            stored
            and stored.filename == name
            and not stored.file_key.startswith(_KEY_PREFIX)
            and not asks_local
        ):
            return None  # an uploaded attachment of that name keeps its usual path
        # HEA-266: an explicit "local file" ask searches the allowed folders even when an
        # uploaded attachment shares the name.
        roots = connection_scopes.folders()
        if not roots:
            if not explicit:
                return None  # a loose name may belong to another handler
            return FileReadTurn(reply=connection_scopes.denied(connection_scopes.NO_CONNECTED_FOLDERS))
        located = await asyncio.to_thread(_locate, name, explicit, roots=roots)
        searched = not (name.startswith("~") or "/" in name) and located not in (None, NO_FOLDERS)
        if not isinstance(located, tuple):
            return None if located is None else FileReadTurn(reply=located, searched=searched)
        path, roots = located
        failure = await _load(path, roots, settings, chat_id)
        if failure is not None:
            return FileReadTurn(reply=failure, searched=searched)
        verb = (match.groupdict().get("verb") or "").lower()
        then = (match["then"] or "").lower()
        if verb in ("find", "open") and not then:
            shown = safe_display_name(path.name)
            return FileReadTurn(
                reply=f"I found {shown} in {path.parent} and opened it. Ask me what it says.",
                searched=searched,
            )
        summary = bool(then) or verb.startswith(("read", "summari"))
        return replace(_view(text, settings, chat_id, summary=summary), searched=searched)
    return _outside_refusal(text)

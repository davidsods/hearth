"""Local file search — Spotlight (macOS) with a safe pure-Python fallback for CI."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from hearth_daemon.tools.platform import is_macos
from hearth_daemon.tools.sanitize import sanitize_search_term

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 25
DEFAULT_TIMEOUT_SEC = 15
SEARCH_ASYNC_TIMEOUT_SEC = 12.0
_FILE_SEARCH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hearth-fs")
WALK_MAX_WALL_SEC = 2.0
WALK_MAX_ENTRIES_SCANNED = 20_000

# Tests may tighten caps without walking the whole home directory.
_walk_wall_sec_override: float | None = None
_walk_max_entries_override: int | None = None


@dataclass(frozen=True)
class FileHit:
    path: Path
    backend: str


def _effective_walk_caps() -> tuple[float, int]:
    wall = _walk_wall_sec_override if _walk_wall_sec_override is not None else WALK_MAX_WALL_SEC
    entries = (
        _walk_max_entries_override
        if _walk_max_entries_override is not None
        else WALK_MAX_ENTRIES_SCANNED
    )
    return wall, entries


def set_walk_search_limits_for_tests(
    *,
    max_wall_sec: float | None = None,
    max_entries: int | None = None,
) -> None:
    """Override walk caps (pytest only)."""
    global _walk_wall_sec_override, _walk_max_entries_override
    _walk_wall_sec_override = max_wall_sec
    _walk_max_entries_override = max_entries


def _expand_roots(roots: list[Path] | None) -> list[Path]:
    if roots:
        return [Path(r).expanduser().resolve() for r in roots]
    if is_macos():
        return [Path.home()]
    # CI / Linux dev: search under cwd only (least surprise in tests).
    return [Path.cwd().resolve()]


def _skip_dir(name: str, dir_path: Path, home: Path) -> bool:
    if name.startswith("."):
        return True
    library = home / "Library"
    try:
        resolved = dir_path.resolve()
        if resolved == library or library in resolved.parents:
            return True
    except OSError:
        return True
    return False


def _walk_search(roots: list[Path], term: str, limit: int) -> list[FileHit]:
    """Portable filename substring search with hard time/entry caps."""
    needle = term.casefold()
    hits: list[FileHit] = []
    max_wall, max_entries = _effective_walk_caps()
    started = time.monotonic()
    home = Path.home()
    scanned = 0
    stack: list[Path] = [r for r in roots if r.exists()]

    while stack and len(hits) < limit:
        if time.monotonic() - started > max_wall:
            logger.info(
                "Walk search stopped: time cap %.1fs (%d scanned)", max_wall, scanned
            )
            break
        if scanned >= max_entries:
            logger.info("Walk search stopped: entry cap %d", max_entries)
            break

        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned >= max_entries or time.monotonic() - started > max_wall:
                        break
                    if entry.is_symlink():
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            child = Path(entry.path)
                            if not _skip_dir(entry.name, child, home):
                                stack.append(child)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    path = Path(entry.path)
                    if needle in path.name.casefold():
                        hits.append(FileHit(path=path, backend="walk"))
                        if len(hits) >= limit:
                            return hits
        except OSError as exc:
            logger.warning("Walk search failed under %s: %s", current, exc)

    if not hits and scanned > 0:
        logger.debug("Walk search: no matches (%d entries scanned)", scanned)
    return hits


def _mdfind_search(roots: list[Path], term: str, limit: int) -> list[FileHit]:
    """
    Spotlight via `mdfind` — arguments only (no shell). Scoped with -onlyin when possible.
    """
    hits: list[FileHit] = []
    safe = sanitize_search_term(term)
    if not safe:
        return hits

    for root in roots:
        if len(hits) >= limit:
            break
        if not root.exists():
            continue
        cmd = [
            "mdfind",
            "-onlyin",
            str(root),
            "-name",
            safe,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=DEFAULT_TIMEOUT_SEC,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("mdfind failed: %s", exc)
            continue
        if proc.returncode != 0 and proc.stderr:
            logger.debug("mdfind stderr: %s", proc.stderr.strip())
        for line in proc.stdout.splitlines():
            p = Path(line.strip())
            if p.is_file():
                hits.append(FileHit(path=p, backend="mdfind"))
                if len(hits) >= limit:
                    break
    return hits


# Injectable backend for tests (always walk).
_walk_only: Callable[[list[Path], str, int], list[FileHit]] | None = None


def set_file_search_backend_for_tests(
    backend: Callable[[list[Path], str, int], list[FileHit]] | None,
) -> None:
    global _walk_only
    _walk_only = backend


def search_files(
    query: str,
    *,
    roots: list[Path] | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[FileHit]:
    """
    Search local files by name substring.

    On macOS uses Spotlight (`mdfind`) when available; falls back to directory walk.
    """
    term = sanitize_search_term(query)
    if not term:
        return []

    expanded = _expand_roots(roots)
    cap = max(1, min(limit, 100))

    if _walk_only is not None:
        return _walk_only(expanded, term, cap)

    if is_macos():
        hits = _mdfind_search(expanded, term, cap)
        if hits:
            return hits
        logger.info("mdfind returned no hits; falling back to walk search")

    return _walk_search(expanded, term, cap)


async def search_files_async(
    query: str,
    *,
    roots: list[Path] | None = None,
    limit: int = DEFAULT_LIMIT,
    timeout_sec: float = SEARCH_ASYNC_TIMEOUT_SEC,
) -> list[FileHit]:
    """Run ``search_files`` off the event loop with a hard asyncio timeout."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(
                _FILE_SEARCH_EXECUTOR,
                lambda: search_files(query, roots=roots, limit=limit),
            ),
            timeout=timeout_sec,
        )
    except asyncio.TimeoutError:
        logger.warning("search_files asyncio timeout query=%r", query)
        return []


def format_file_hits(hits: list[FileHit]) -> str:
    if not hits:
        return "No matching files found."
    lines = [f"- {h.path} ({h.backend})" for h in hits]
    return f"Found {len(hits)} file(s):\n" + "\n".join(lines)
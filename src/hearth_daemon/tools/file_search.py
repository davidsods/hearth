"""Local file search — Spotlight (macOS) with a safe pure-Python fallback for CI."""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from hearth_daemon.tools.platform import is_macos
from hearth_daemon.tools.sanitize import sanitize_search_term

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 25
DEFAULT_TIMEOUT_SEC = 20


@dataclass(frozen=True)
class FileHit:
    path: Path
    backend: str


def _expand_roots(roots: list[Path] | None) -> list[Path]:
    if roots:
        return [Path(r).expanduser().resolve() for r in roots]
    if is_macos():
        return [Path.home()]
    # CI / Linux dev: search under cwd only (least surprise in tests).
    return [Path.cwd().resolve()]


def _walk_search(roots: list[Path], term: str, limit: int) -> list[FileHit]:
    """Portable filename substring search (no shell, no arbitrary code)."""
    needle = term.casefold()
    hits: list[FileHit] = []
    for root in roots:
        if not root.exists():
            logger.warning("File search root missing: %s", root)
            continue
        try:
            for path in root.rglob("*"):
                if not path.is_file():
                    continue
                if needle in path.name.casefold():
                    hits.append(FileHit(path=path, backend="walk"))
                    if len(hits) >= limit:
                        return hits
        except OSError as exc:
            logger.warning("Walk search failed under %s: %s", root, exc)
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


def format_file_hits(hits: list[FileHit]) -> str:
    if not hits:
        return "No matching files found."
    lines = [f"- {h.path} ({h.backend})" for h in hits]
    return f"Found {len(hits)} file(s):\n" + "\n".join(lines)
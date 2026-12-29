"""Read-only local file search for hearth-nb (logic ported from ``hearth_daemon.tools.file_search``)."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb import connection_scopes
from hearth_nb.settings import SIGNED_IN_PROFILE_NAME
from hearth_nb.tools.file_search_sanitize import sanitize_search_term

HEARTH_NB_FILE_SEARCH_ENABLED_ENV = "HEARTH_NB_FILE_SEARCH_ENABLED"

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_FILE_BYTES = 256_000
MAX_SNIPPET_CHARS = 1_500
WALK_MAX_WALL_SEC = 2.0
WALK_MAX_ENTRIES_SCANNED = 20_000
SEARCH_ASYNC_TIMEOUT_SEC = 12.0

_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hearth-nb-fs")

_DENIED_DIR_NAMES = frozenset({".hearth", ".ssh", ".nanobot", SIGNED_IN_PROFILE_NAME})
_DENIED_BASENAMES = frozenset({".env", "test-bot.env", "telegram-bot-token"})
_TEXT_SUFFIXES = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".json",
        ".yaml",
        ".yml",
        ".py",
        ".swift",
        ".html",
        ".htm",
        ".csv",
        ".log",
        ".xml",
        ".rst",
    }
)

_walk_wall_sec_override: float | None = None
_walk_max_entries_override: int | None = None


def file_search_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_FILE_SEARCH_ENABLED_ENV)


def set_walk_search_limits_for_tests(
    *,
    max_wall_sec: float | None = None,
    max_entries: int | None = None,
) -> None:
    global _walk_wall_sec_override, _walk_max_entries_override
    _walk_wall_sec_override = max_wall_sec
    _walk_max_entries_override = max_entries


def _effective_walk_caps() -> tuple[float, int]:
    wall = (
        _walk_wall_sec_override if _walk_wall_sec_override is not None else WALK_MAX_WALL_SEC
    )
    entries = (
        _walk_max_entries_override
        if _walk_max_entries_override is not None
        else WALK_MAX_ENTRIES_SCANNED
    )
    return wall, entries


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _configured_search_roots(extra: list[Path] | None = None) -> list[Path] | None:
    """Return None only when legacy callers may use the platform fallback."""
    if connection_scopes.enabled():
        return connection_scopes.folders()
    if extra:
        return [Path(r).expanduser().resolve() for r in extra]
    env_roots = os.environ.get("HEARTH_FILE_SEARCH_ROOTS", "")
    parts = [p.strip() for p in env_roots.split(",") if p.strip()]
    if parts:
        return [Path(p).expanduser().resolve() for p in parts]
    return None


def expand_search_roots(extra: list[Path] | None = None) -> list[Path]:
    configured = _configured_search_roots(extra)
    if configured is not None:
        return configured
    if _is_macos():
        return [Path.home().resolve()]
    return [Path.cwd().resolve()]


def _skip_dir(name: str, dir_path: Path, home: Path) -> bool:
    if name in _DENIED_DIR_NAMES or name.startswith("."):
        return True
    library = home / "Library"
    try:
        resolved = dir_path.resolve()
        if resolved == library or library in resolved.parents:
            return True
    except OSError:
        return True
    return False


def _basename_denied(name: str) -> bool:
    low = name.casefold()
    if low in _DENIED_BASENAMES:
        return True
    return low.endswith(".env")


def _path_components_denied(path: Path) -> bool:
    for part in path.parts:
        if part.casefold() in _DENIED_DIR_NAMES:
            return True
        if _basename_denied(part):
            return True
    return False


def path_allowed_for_read(path: Path, roots: list[Path]) -> Path | None:
    """Resolve ``path`` and ensure it stays under an allowed root (no symlink escape)."""
    try:
        resolved = path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    if ".." in path.parts:
        return None
    if _path_components_denied(resolved) or not connection_scopes.permits(resolved):
        return None
    for root in roots:
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    return None


def _read_snippet(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if len(data) > MAX_FILE_BYTES:
        data = data[:MAX_FILE_BYTES]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = data.decode("utf-8", errors="replace")
        except OSError:
            return ""
    if len(text) > MAX_SNIPPET_CHARS:
        text = text[:MAX_SNIPPET_CHARS] + "…"
    return text


def _wrap_untrusted_snippet(path: Path, snippet: str) -> str:
    from hearth_nb.documents.sanitize import sanitize_document_text
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    cleaned = sanitize_document_text(snippet)
    if not cleaned.strip():
        return ""
    label = f"file:{path}"
    return adopt_research_page_for_tool(label, cleaned)


@dataclass(frozen=True)
class FileSearchHit:
    path: Path
    match: str  # "name" | "content"
    snippet: str | None = None


def _name_matches(path: Path, needle: str) -> bool:
    name = path.name.casefold()
    # "quarterly budget" must find quarterly-budget.txt: every query word, any separator.
    words = re.findall(r"[^\W_]+", needle)
    return needle in name or (len(words) > 1 and set(words) <= set(re.findall(r"[^\W_]+", name)))


def _content_matches(path: Path, needle: str) -> str | None:
    if path.suffix.casefold() not in _TEXT_SUFFIXES and path.suffix:
        return None
    snippet = _read_snippet(path)
    if not snippet or needle not in snippet.casefold():
        return None
    return snippet


def search_files_walk(
    query: str,
    *,
    roots: list[Path] | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[FileSearchHit]:
    term = sanitize_search_term(query)
    if not term:
        return []
    needle = term.casefold()
    expanded = _configured_search_roots(roots) or []
    cap = max(1, min(limit, MAX_LIMIT))
    hits: list[FileSearchHit] = []
    max_wall, max_entries = _effective_walk_caps()
    started = time.monotonic()
    home = Path.home()
    scanned = 0
    stack: list[Path] = [r for r in expanded if r.is_dir()]

    while stack and len(hits) < cap:
        if time.monotonic() - started > max_wall or scanned >= max_entries:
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
                    candidate = Path(entry.path)
                    allowed = path_allowed_for_read(candidate, expanded)
                    if allowed is None:
                        continue
                    if _name_matches(allowed, needle):
                        hits.append(FileSearchHit(path=allowed, match="name"))
                        if len(hits) >= cap:
                            return hits
                        continue
                    snippet = _content_matches(allowed, needle)
                    if snippet:
                        hits.append(
                            FileSearchHit(path=allowed, match="content", snippet=snippet)
                        )
                        if len(hits) >= cap:
                            return hits
        except OSError:
            continue
    return hits


def format_file_search_hits(hits: list[FileSearchHit]) -> str:
    if not hits:
        return (
            "No matching files found (or search timed out). "
            "Do not claim files were found."
        )
    lines: list[str] = [f"Found {len(hits)} file(s):"]
    for hit in hits:
        lines.append(f"- {hit.path} ({hit.match})")
        if hit.snippet:
            wrapped = _wrap_untrusted_snippet(hit.path, hit.snippet)
            if wrapped:
                lines.append(wrapped)
    return "\n".join(lines)


async def search_files_async(
    query: str,
    *,
    roots: list[Path] | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[FileSearchHit]:
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(
                _EXECUTOR,
                lambda: search_files_walk(query, roots=roots, limit=limit),
            ),
            timeout=SEARCH_ASYNC_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        return []


class SearchLocalFilesTool(Tool):
    @property
    def name(self) -> str:
        return "search_local_files"

    @property
    def description(self) -> str:
        return (
            "Search local files by name or text snippet under configured roots. Read-only."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        }

    async def execute(self, query: str = "", limit: int = 25, **_: Any) -> ToolResult:
        if not file_search_enabled():
            return ToolResult(
                "TOOL_ERROR: Local file search is disabled (HEARTH_NB_FILE_SEARCH_ENABLED=false)."
            )
        term = sanitize_search_term(query)
        if not term:
            return ToolResult("TOOL_ERROR: file search query must not be empty.")
        cap = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
        roots = [root for root in _configured_search_roots() or [] if root.is_dir()]
        if not roots:
            return ToolResult(connection_scopes.denied(connection_scopes.FILE_DENIED))
        hits = await search_files_async(term, roots=roots, limit=cap)
        return ToolResult(format_file_search_hits(hits))

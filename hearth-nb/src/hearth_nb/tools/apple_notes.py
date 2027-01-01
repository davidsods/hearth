"""Local, read-only Apple Notes tools and their deterministic chat commands."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from abc import abstractmethod
from typing import Any, Literal

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb import connection_scopes
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value

FLAG = "HEARTH_NB_APPLE_NOTES_ENABLED"
UNAVAILABLE = "I couldn't read Apple Notes just now."
DENIED = (
    "Apple Notes access was denied. Open System Settings → Privacy & Security → "
    "Automation and allow Hearth (or the app running it) to control Notes. Then try again."
)


def _notes_denied_copy() -> str:
    from hearth_nb.permission_check.messages import tool_denied_message

    return tool_denied_message("automation_notes", legacy=DENIED)
_SEARCH = re.compile(
    r"(?:please\s+)?(?:(?:find|look up)\s+(?:(?:my|a|the)\s+)?"
    r"(?:apple\s+)?note\s+(?:about|containing|for)|"
    r"search\s+(?:(?:my|the)\s+)?(?:apple\s+)?notes(?:\s+app)?\s+for)\s+(.+)",
    re.I,
)
_NAMED_NOTE = re.compile(r"(?:please\s+)?find\s+my\s+([\w'’-]+(?:[ \t]+[\w'’-]+){0,4})\s+note", re.I)
_READ = re.compile(r"(?:please\s+)?read\s+(?:my\s+)?apple\s+note\s+([^\s,;!?]+)", re.I)
_QUERY_BOUNDARY = re.compile(r"\b(?:and|or|then|but|also)\b|\s&\s|[;,!?\r\n]|\.(?=\s)", re.I)
_OTHER_NOTE_TYPE = re.compile(r"\b(?:voice|audio|video|sticky)\Z", re.I)
_TRAILING_PUNCTUATION = " \t\r\n.,!?;:"

_TRASH_LOOKUP = """
function recentlyDeletedName() {
    ObjC.import("Foundation");
    const bundle = $.NSBundle.bundleWithPath("/System/Library/PrivateFrameworks/NotesShared.framework");
    if (bundle.isNil()) return null;
    return ObjC.unwrap(bundle.localizedStringForKeyValueTable(
        "Recently Deleted", "Recently Deleted", "Localizable"
    ));
}
"""

# Require a false passwordProtected value even if the user unlocked the note in Notes.
_SCRIPT = _TRASH_LOOKUP + """
function run(argv) {
    const args = JSON.parse(argv[0]);
    const notes = Application("com.apple.Notes").notes;
    const trash = recentlyDeletedName();
    const isDeleted = name => name === "Recently Deleted" || name === trash;
    if (args.id) {
        const note = notes.byId(args.id);
        if (!note.exists()) return JSON.stringify({locked: false});
        const folder = note.container().name();
        if (typeof folder !== "string") throw new Error("Missing Apple Notes folder");
        if (isDeleted(folder)) return JSON.stringify({locked: false});
        if (note.passwordProtected() !== false) return JSON.stringify({locked: true});
        const chars = Array.from(note.plaintext());
        const limit = args.require_complete ? 65536 : 3000;
        return JSON.stringify({
            text: chars.slice(0, limit).join(""), truncated: chars.length > limit
        });
    }

    const ids = notes.id();
    const titles = notes.name();
    const protection = notes.passwordProtected();
    const currentIds = notes.id();
    // Avoid pairing a note with another note's lock state if the list changed.
    if (![ids, titles, protection, currentIds].every(Array.isArray) ||
        ids.length !== titles.length || ids.length !== protection.length ||
        ids.length !== currentIds.length || ids.some((id, i) => id !== currentIds[i])) {
        throw new Error("Inconsistent Apple Notes metadata");
    }
    const rows = [];
    let locked = 0;
    const query = args.query.toLowerCase().replace(/\\s+/g, " ");
    for (let i = 0; i < ids.length && (!args.modified_since || i < 100) && rows.length < args.limit; i++) {
        const id = ids[i];
        const title = titles[i];
        if (typeof id !== "string" || typeof title !== "string") continue;
        try {
            const note = notes.byId(id);
            const folder = note.container().name();
            if (typeof folder !== "string" || isDeleted(folder)) continue;
            if (protection[i] !== false || ((args.full_text || args.modified_since) && note.passwordProtected() !== false)) {
                locked++;
                continue;
            }
            if (args.modified_since && note.modificationDate() < new Date(args.modified_since)) continue;
            if (args.title_only) {
                if (title.toLowerCase().replace(/\\s+/g, " ").trim() === query &&
                    (!args.folder || folder.toLowerCase() === args.folder.toLowerCase())) {
                    rows.push({id: id, title: title, folder: folder,
                        modified_date: note.modificationDate().toISOString()});
                }
                continue;
            }
            const plaintext = note.plaintext();
            const body = (args.modified_since ? plaintext : plaintext.replace(/\\s+/g, " ")).trim();
            const index = body.toLowerCase().indexOf(query);
            if (index === -1 && !title.toLowerCase().includes(query)) continue;
            const start = Array.from(body.slice(0, Math.max(0, index - 45))).length;
            const chars = Array.from(body);
            rows.push({
                id: id,
                title: Array.from(title).slice(0, 100).join(""),
                folder: Array.from(folder).slice(0, 80).join(""),
                modified_date: note.modificationDate().toISOString(),
                ...(args.full_text ? {text: plaintext} : {}),
                snippet: (start ? "…" : "") + chars.slice(start, start + 180).join("") +
                    (start + 180 < chars.length ? "…" : "")
            });
        } catch (error) {
            if ([-1743, -1712].includes(error.errorNumber)) throw error;
            // A note can disappear or fail to return a property during the scan.
            continue;
        }
    }
    return JSON.stringify({rows: rows, locked: locked});
}
"""


class NotesError(Exception):
    """A plain, user-facing bridge failure."""


NotesPermission = Literal["granted", "denied"]

_TEST_NOTES_ROWS: tuple[dict[str, str], ...] | None = None
_TEST_NOTES_PERMISSION: NotesPermission = "granted"


def apple_notes_enabled() -> bool:
    return flag_env_value(FLAG)


def set_apple_notes_fixture_for_tests(
    rows: tuple[dict[str, str], ...] | None,
    *,
    permission: NotesPermission = "granted",
) -> None:
    global _TEST_NOTES_ROWS, _TEST_NOTES_PERMISSION
    _TEST_NOTES_ROWS = rows
    _TEST_NOTES_PERMISSION = permission


def reset_apple_notes_fixture_for_tests() -> None:
    set_apple_notes_fixture_for_tests(None)


def _fixture_search(arguments: dict[str, Any]) -> dict[str, Any]:
    if _TEST_NOTES_PERMISSION != "granted":
        raise NotesError(_notes_denied_copy())
    query = str(arguments.get("query") or "").lower()
    limit = max(1, int(arguments.get("limit") or 5))
    hits: list[dict[str, str]] = []
    locked = 0
    for row in _TEST_NOTES_ROWS or ():
        if (since := arguments.get("modified_since")) and (row.get("modified_date", "") < since or row.get("locked")):
            continue
        title = str(row.get("title") or "")
        body = str(row.get("body") or "")
        folder = str(row.get("folder") or "Notes")
        hay = f"{title}\n{body}".lower()
        if arguments.get("title_only"):
            if " ".join(title.lower().split()) != query or (arguments["folder"] or folder).lower() != folder.lower():
                continue
        elif query and query not in hay:
            continue
        stored_body = str(row.get("body") or body)
        snippet = str(row.get("snippet") or stored_body[:180])
        hits.append(
            {
                "id": str(row.get("id") or f"note-{len(hits) + 1}"),
                "title": title,
                "folder": folder,
                "modified_date": str(row.get("modified_date") or "2026-12-08T12:00:00+00:00"),
                "snippet": snippet,
                **({"text": stored_body} if arguments.get("full_text") else {}),
            }
        )
        if len(hits) >= limit:
            break
    return {"rows": hits, "locked": locked}


def read_apple_note_text(note_id: str, *, require_complete: bool = False) -> dict[str, Any]:
    if not apple_notes_enabled():
        return {"error": "Apple Notes access is disabled."}
    note_id = str(note_id or "").strip()
    if not note_id:
        return {"error": UNAVAILABLE}
    args = {"id": note_id, **({"require_complete": True} if require_complete else {})}
    if _TEST_NOTES_ROWS is not None:
        try:
            payload = _invoke(args)
            if isinstance(payload, dict) and payload.get("locked") is False:
                return {"error": "I couldn't find an Apple note with that ID."}
            return {"text": str(payload.get("text") or "")}
        except NotesError as exc:
            return {"error": str(exc)}
    try:
        payload = _invoke(args)
        if require_complete and payload.get("truncated"):
            return {"error": "Choose a shorter Apple note."}
        if isinstance(payload, dict) and payload.get("locked") is False:
            return {"error": "I couldn't find an Apple note with that ID."}
        return {"text": str(payload.get("text") or "")}
    except NotesError as exc:
        return {"error": str(exc)}


def scan_apple_notes(
    query: str, *, limit: int = 10, title_only: bool = False, folder: str = "", full_text: bool = False,
    modified_since: str = "",
) -> dict[str, Any]:
    if not apple_notes_enabled():
        return {"rows": [], "error": "Apple Notes access is disabled."}
    args = {"query": query.strip(), "limit": int(limit), **({"modified_since": modified_since} if modified_since else {})}
    if full_text:
        args["full_text"] = True
    if title_only:
        args.update(query=" ".join(query.lower().split()), title_only=True, folder=folder)
    if _TEST_NOTES_ROWS is not None:
        try:
            return _fixture_search(args)
        except NotesError as exc:
            return {"rows": [], "error": str(exc)}
    if "id" in args:
        raise ValueError("scan_apple_notes only supports search")
    try:
        return _invoke(args)
    except NotesError as exc:
        return {"rows": [], "error": str(exc)}


def _invoke(arguments: dict[str, Any]) -> Any:
    if _TEST_NOTES_ROWS is not None:
        if "id" in arguments:
            note_id = str(arguments.get("id") or "")
            for row in _TEST_NOTES_ROWS:
                if str(row.get("id") or "") == note_id:
                    return {"text": str(row.get("body") or ""), "truncated": False}
            return {"locked": False}
        return _fixture_search(arguments)
    if not connection_scopes.has_saved_connection("apple_notes"):
        raise NotesError(connection_scopes.denied("Connect Apple Notes in Connections, then ask again."))
    return _invoke_live(_SCRIPT, arguments)


def _invoke_live(script: str, arguments: dict[str, Any], *, unavailable: str = UNAVAILABLE) -> Any:
    if sys.platform != "darwin":
        raise NotesError("Apple Notes access requires macOS.")
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script, json.dumps(arguments)],
            capture_output=True, text=True, encoding="utf-8", timeout=5 if arguments.get("modified_since") else 30, check=False,
        )
        if proc.returncode:
            if re.search(r"\bnot authorized to send apple events\b|\(-1743\)", proc.stderr, re.I):
                raise NotesError(_notes_denied_copy())
            raise NotesError(unavailable)
        return json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise NotesError(unavailable) from None


_TEXT = {"type": "string", "minLength": 1, "maxLength": 512, "pattern": r"\S"}


class _NotesTool(Tool):
    read_only = True

    @abstractmethod
    def _result(self, data: Any) -> ToolResult: ...

    async def execute(self, **arguments: Any) -> ToolResult:
        if not flag_env_value(FLAG):
            return ToolResult.error("Apple Notes access is disabled.")
        if self.validate_params(arguments):
            return ToolResult.error("Invalid Apple Notes request. Provide a valid search query or note ID.")
        arguments = {
            key: value.strip() if isinstance(value, str) else value
            for key, value in arguments.items()
        }
        if "query" in arguments:
            arguments.setdefault("limit", 5)
        try:
            return self._result(await to_thread_with_context(_invoke, arguments))
        except NotesError as exc:
            return ToolResult.error(str(exc))
        except (KeyError, TypeError, ValueError):
            return ToolResult.error(UNAVAILABLE)


def _line(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError("Invalid Notes field")
    return " ".join(sanitize_document_text(text).split())


class SearchAppleNotesTool(_NotesTool):
    name = "search_apple_notes"
    description = "Search unlocked Apple Notes by title or body text."
    parameters = {
        "type": "object",
        "properties": {"query": _TEXT, "limit": {"type": "integer", "minimum": 1, "maximum": 10}},
        "required": ["query"],
        "additionalProperties": False,
    }

    def _result(self, data: Any) -> ToolResult:
        rows, locked = data["rows"], data["locked"]
        if not isinstance(rows, list) or type(locked) is not int or locked < 0:
            raise ValueError("Invalid Notes search response")
        lines = [
            f"{_line(row['title']) or '(Untitled)'} — {_line(row['folder'])} "
            f"({_line(row['modified_date'])})\n"
            f"{_line(row['snippet'])}\n"
            f"Read Apple note {_line(row['id'])}"
            for row in rows
        ]
        if not lines:
            lines.append("No matching Apple Notes found.")
        if locked:
            lines.append(f"Skipped {locked} locked Apple Notes.")
        return ToolResult("\n\n".join(lines))


class ReadAppleNoteTool(_NotesTool):
    name = "read_apple_note"
    description = "Read the plain text of an unlocked Apple note by its search result ID."
    parameters = {
        "type": "object",
        "properties": {"id": _TEXT},
        "required": ["id"],
        "additionalProperties": False,
    }

    def _result(self, data: Any) -> ToolResult:
        if not isinstance(data, dict):
            raise ValueError("Invalid Notes read response")
        if data.get("locked") is True:
            return ToolResult.error("That Apple note is locked.")
        if data.get("locked") is False:
            return ToolResult.error("I couldn't find an Apple note with that ID.")
        text, truncated = data["text"], data["truncated"]
        if not isinstance(text, str) or type(truncated) is not bool:
            raise ValueError("Invalid Notes read response")
        body = sanitize_document_text(text) or "That Apple note has no displayable text."
        return ToolResult(body + ("\n\n[Note truncated]" if truncated else ""))


def apple_notes_request(text: str) -> tuple[_NotesTool, dict[str, Any], str] | None:
    if not flag_env_value(FLAG):
        return None
    text = text.strip().rstrip(_TRAILING_PUNCTUATION)
    if match := _READ.fullmatch(text):
        tool, args = ReadAppleNoteTool(), {"id": match[1]}
    elif match := _SEARCH.fullmatch(text) or _NAMED_NOTE.fullmatch(text):
        query = match[1]
        if _QUERY_BOUNDARY.search(query) or (match.re is _NAMED_NOTE and _OTHER_NOTE_TYPE.search(query)):
            return None
        tool, args = SearchAppleNotesTool(), {"query": query}
    else:
        return None
    return tool, args, text[:match.start(1)].rstrip()

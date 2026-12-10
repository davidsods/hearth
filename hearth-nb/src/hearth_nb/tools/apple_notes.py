"""Local, read-only Apple Notes tools and their deterministic chat commands."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from abc import abstractmethod
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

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

# Require a false passwordProtected value even if the user unlocked the note in Notes.
_SCRIPT = """
function recentlyDeletedName() {
    ObjC.import("Foundation");
    const bundle = $.NSBundle.bundleWithPath("/System/Library/PrivateFrameworks/NotesShared.framework");
    if (bundle.isNil()) return null;
    return ObjC.unwrap(bundle.localizedStringForKeyValueTable(
        "Recently Deleted", "Recently Deleted", "Localizable"
    ));
}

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
        return JSON.stringify({
            text: chars.slice(0, 3000).join(""), truncated: chars.length > 3000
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
    for (let i = 0; i < ids.length && rows.length < args.limit; i++) {
        const id = ids[i];
        const title = titles[i];
        if (typeof id !== "string" || typeof title !== "string") continue;
        try {
            const note = notes.byId(id);
            const folder = note.container().name();
            if (typeof folder !== "string" || isDeleted(folder)) continue;
            if (protection[i] !== false) {
                locked++;
                continue;
            }
            const body = note.plaintext().replace(/\\s+/g, " ").trim();
            const index = body.toLowerCase().indexOf(query);
            if (index === -1 && !title.toLowerCase().includes(query)) continue;
            const start = Array.from(body.slice(0, Math.max(0, index - 45))).length;
            const chars = Array.from(body);
            rows.push({
                id: id,
                title: Array.from(title).slice(0, 100).join(""),
                folder: Array.from(folder).slice(0, 80).join(""),
                modified_date: note.modificationDate().toISOString(),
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


def _invoke(arguments: dict[str, Any]) -> Any:
    if sys.platform != "darwin":
        raise NotesError("Apple Notes access requires macOS.")
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", _SCRIPT, json.dumps(arguments)],
            capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        )
        if proc.returncode:
            if re.search(r"\bnot authorized to send apple events\b|\(-1743\)", proc.stderr, re.I):
                raise NotesError(_notes_denied_copy())
            raise NotesError(UNAVAILABLE)
        return json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise NotesError(UNAVAILABLE) from None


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

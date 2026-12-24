"""Plan reversible edits to existing Apple Notes through the Notes write approval."""
import base64
import hashlib
import json
import os
import re
from html import escape, unescape
from time import time_ns
from typing import Any, Callable

from hearth_nb.approvals_store import APPLE_NOTES_WRITE_ACTION, ApprovalRow, ApprovalsStore, ApprovalStatus
from hearth_nb.tools.apple_notes import NotesError

FLAG = "HEARTH_NB_APPLE_NOTES_EDIT_ENABLED"
OPERATIONS = frozenset({"edit", "rename", "move"})
Bridge = Callable[[dict[str, Any]], dict[str, Any]]
_STATE_KEYS = ("note_id", "title", "folder", "folder_id", "modified", "body_hash")
_MISSING = "I couldn't find that Apple Notes folder or note."
_CHANGED = "The Apple Notes target changed. Request a new approval."
_UNSAFE = "I can only change unlocked, unshared Apple Notes outside Recently Deleted."
_HELP = ('Use Change the wifi line in my House note to new text, '
         'Edit Apple note "House": "old text" -> "new text", '
         'Rename Apple note "House" to "Trip Plan", or Move Apple note "House" to "Travel".')
_FIELD = r'"[^"\r\n]+"|[^"\r\n]+?'
_NAMED = re.compile(rf"(?:apple note +(?:(?P<by_id>id) +)?(?P<title>{_FIELD})|"
                    rf"(?:my |the )?(?P<name>{_FIELD}) +note)(?: +in +(?P<folder>{_FIELD}))?", re.I)
_TARGET = r'(?:"[^"\r\n]*"|[^"\r\n])+?'
_QUOTED = r'"(?:[^"\\\x00-\x1f]|\\.)*"'
_EXACT = re.compile(rf"edit +({_TARGET}): *({_QUOTED}) *-> *({_QUOTED})", re.I)
_LINE = re.compile(rf"change +(?:the +)?(.+?) +line +in +({_TARGET}) +to +(.+)", re.I)
_ORGANIZE = re.compile(rf"(rename|move) +({_TARGET}) +to +(.+)", re.I)
_UNDO = re.compile(r"undo apple notes change +([A-Za-z0-9_-]{32})", re.I)


def enabled() -> bool:
    return os.getenv(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def parse(text: str) -> dict[str, str] | str | None:
    if not enabled():
        return None
    text = re.sub(r"^please +", "", text.strip(), flags=re.I)
    if match := _UNDO.fullmatch(text):
        return {"operation": "undo", "undo_id": match[1]}
    if match := _EXACT.fullmatch(text):
        target = match[1]
        try:
            request = {"operation": "edit", "old": json.loads(match[2]), "after": json.loads(match[3])}
        except ValueError:
            return _HELP
    elif match := _LINE.fullmatch(text):
        target = match[2]
        request = {"operation": "edit", "label": match[1], "after": match[3]}
    elif match := _ORGANIZE.fullmatch(text):
        target = match[2]
        request = {"operation": match[1].lower(), "after": match[3].strip().strip('"')}
    else:
        return None
    if target.lower() in {"it", "that note"}:
        request["recent"] = "1"
    elif named := _NAMED.fullmatch(target):
        title = (named["title"] or named["name"]).strip().strip('"')
        request.update(title=title, folder=(named["folder"] or "").strip().strip('"'))
        if named["by_id"]:
            request["note_id"] = title
    else:
        return None
    if not request["after"].strip() or request.get("old") == "" or any(
        (ord(c) < 32 and c not in "\n\t") or 0xD800 <= ord(c) <= 0xDFFF
        for c in request["after"] + request.get("old", "")
    ):
        return _HELP
    return request


def _text_hash(body: str) -> str:
    return base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()


# Inline formatting inside the selected text would be lost on HTML reimport.
_BREAK = r"(?:<br\s*/?>|</div>\s*<div>|</p>\s*<p>)"
_HTML_TEXT = re.compile(rf"({_BREAK})|<[^>]*>|([^<]+)", re.I)


def _plaintext(html: str) -> str:
    return "".join("\n" if br else unescape(text) for br, text in _HTML_TEXT.findall(html))


def _patch(body: str, text: str, start: int, before: str, after: str) -> tuple[int, str, str]:
    span = _BREAK.join([r"[^<>\r\n]*"] * len(before.split("\n")))
    for match in re.finditer(rf"(?<=>)(?=({span})(?=<|$))", body, re.I):
        fragment = match[1]
        if _plaintext(fragment) != before:
            continue
        # Both sides must agree with the plaintext snapshot at the selected location.
        prefix = body[:match.start()]
        if (_plaintext(prefix) == text[:start]
                and _plaintext(body[match.start() + len(fragment):]) == text[start + len(before):]):
            separators = re.findall(_BREAK, fragment, re.I)
            # Changing block boundaries can restyle neighboring text.
            if (len(set(separators)) > 1
                    or (before.count("\n") != after.count("\n")
                        and any(separator.startswith("</") for separator in separators))):
                break
            return (len(prefix.encode("utf-16-le")) // 2, fragment,
                    (separators[0] if separators else "<br>").join(map(escape, after.split("\n"))))
    raise NotesError("I couldn't isolate that text without changing the note's formatting.")


def _record(store: ApprovalsStore | None, chat_id: str, user_id: str, undo_id: str | None) -> ApprovalRow | None:
    if store is None:
        return None
    if undo_id:
        return store.get_by_id(undo_id)
    # Resolve pronouns from the latest verified change by this sender in this chat.
    with store._lock:
        row = store._conn.execute(
            "SELECT id FROM approvals WHERE chat_id=? AND user_id=? AND tool=? AND status=? "
            "AND json_type(extra_json, '$.notes_edit_result')='object' ORDER BY rowid DESC LIMIT 1",
            (chat_id, user_id, APPLE_NOTES_WRITE_ACTION, ApprovalStatus.EXECUTED.value),
        ).fetchone()
    return store.get_by_id(row[0]) if row else None


def plan(
    request: dict[str, str], bridge: Bridge, store: ApprovalsStore | None, chat_id: str, user_id: str,
) -> dict[str, Any]:
    op = request["operation"]
    undo_id = request.get("undo_id")
    previous = None
    if undo_id or request.get("recent"):
        record = _record(store, chat_id, user_id, undo_id)
        previous = record.extra.get("notes_edit_result") if (
            record and record.chat_id == chat_id and record.user_id == user_id
            and record.tool == APPLE_NOTES_WRITE_ACTION and record.status == ApprovalStatus.EXECUTED.value
        ) else None
        if not previous:
            raise NotesError("Specify the Apple note by title or ID, or use the undo command from a completed change.")
        request = {**request, "note_id": record.args["note_id"], "title": "", "folder": ""}
        if undo_id:
            op = record.args["operation"]
            if not record.extra.get("notes_edit_undoable"):
                raise NotesError("Undo is unavailable for that Apple Notes change.")
            request.update(operation=op, after=record.args["before"])
    rows = bridge({**request, "organize": True})["rows"]
    if not rows:
        raise NotesError(_MISSING)
    if len(rows) > 1:
        choices = [f"{row['folder']!r} — ID {json.dumps(row['note_id'])}" for row in rows[:10]]
        raise NotesError("\n".join(["Multiple Apple Notes match. Which note? Specify its folder or use Apple note ID.",
                                    *choices]))
    row = rows[0]
    if row.get("locked") or row.get("shared") or row.get("trashed"):
        raise NotesError(_UNSAFE)
    state = {key: row[key] for key in _STATE_KEYS}
    if undo_id and state != previous:
        raise NotesError(_CHANGED)
    after = request["after"]
    change = {"operation": op, "organize": True, **state, "after": after}
    if undo_id:
        change["undo_id"] = undo_id
    if op == "edit":
        if "html" not in row:
            raise NotesError("I can edit text in Apple Notes with simple formatting and no attachments.")
        text = row["text"]
        if undo_id:
            original = record.args
            before, start = original["after"], original["text_offset"]
            change.update(offset=original["offset"], old_html=original["new_html"], new_html=original["old_html"])
        else:
            if label := request.get("label"):
                pattern = rf"[^\S\n]*(?i:{re.escape(label)})(?=[^\S\n]|[:=]|$).*"
            else:
                pattern = re.escape(request["old"])
            hits = list(re.finditer(rf"(?m)^(?:{pattern})$", text))
            if len(hits) != 1 or hits[0].start() == 0 and text.split("\n", 1)[0] == row["title"]:
                raise NotesError("Specify one unique line or section of the note body. Use Rename to change its title.")
            before, start = hits[0][0], hits[0].start()
            change["offset"], change["old_html"], change["new_html"] = _patch(row["html"], text, start, before, after)
        change.update(text_offset=start, text_hash=_text_hash(text[:start] + after + text[start + len(before):]))
    elif op == "rename":
        before = row["title"]
    else:
        before = row["folder"]
        destination = {"destination_id": record.args["folder_id"]} if undo_id else {"destination": after}
        folders = bridge({"operation": op, "organize": True, **destination})["rows"]
        if len(folders) > 1:
            raise NotesError("Multiple Apple Notes folders match. Use the full folder path.")
        if not folders or undo_id and folders[0]["folder_id"] != destination["destination_id"]:
            raise NotesError(_MISSING)
        dest = folders[0]
        if dest["shared"] or dest["trashed"] or dest["account_id"] != row["account_id"]:
            raise NotesError("Choose an unshared folder in the same Apple Notes account.")
        change.update(after=dest["folder"], destination_id=dest["folder_id"])
    if before == change["after"]:
        raise NotesError("That Apple Notes change is already in place.")
    return {**change, "before": before}


def apply(
    plan: dict[str, Any], bridge: Bridge, store: ApprovalsStore, check_preview: Callable[[dict[str, Any]], str],
) -> str:
    result = bridge({**plan, "apply": True})
    if result.get("changed"):
        return _CHANGED
    if result.get("state"):
        record = store.get_by_id(plan["action_id"])
        undoable = result["undoable"] and (plan["operation"] != "edit" or "text_offset" in plan)
        if undoable:
            try:
                check_preview({**plan, **result["state"], "undo_id": record.id,
                               "before": plan["after"], "after": plan["before"]})
            except NotesError:
                undoable = False
        store.update_extra(record.id, {**record.extra, "notes_edit_result": result["state"],
                                       "notes_edit_undoable": undoable})
        if not undoable:
            return "Changed the Apple note. Undo is unavailable for this change."
        return f'Changed the Apple note. To undo, say Undo Apple Notes change {record.id}'
    return "I couldn't verify the Apple Notes change. Check Notes before trying again."


SCRIPT = r"""
    if (args.organize) {
        const op = args.operation;
        const changed = JSON.stringify({changed: true});
        const exact = {considering: ["case", "diacriticals", "white space", "hyphens", "punctuation"]};
        function snapshot(note, folder, body) {
            const {folder_id, folder: path} = target(folder);
            return {note_id: note.id(), title: note.name(), folder: path, folder_id,
                modified: note.modificationDate().getTime(), body_hash: bodyHash(body)};
        }
        const simple = (note, body) => canAppend(note, body.replace(/<\/?h[1-6]>/gi, ""));
        if (!args.apply && (args.destination || args.destination_id)) {
            const folders = args.destination_id ? [app.folders.byId(args.destination_id)] : app.folders();
            return JSON.stringify({rows: folders.filter(folder => folder.exists() && usable(folder) &&
                (args.destination_id || [folder.name(), target(folder).folder].some(
                    n => n.toLowerCase() === args.destination.toLowerCase()))
            ).map(target)});
        }
        if (!args.apply) {
            const candidates = args.note_id ? [app.notes.byId(args.note_id)] : app.notes.whose({name: args.title})();
            const rows = [];
            for (const note of candidates) {
                if (!note.exists() || !matchesFolder(note.container())) continue;
                const info = target(note.container());
                const locked = note.passwordProtected() !== false || note.shared() !== false;
                const row = {...info, note_id: note.id(), title: note.name(), locked};
                if (!locked && !info.shared && !info.trashed) {
                    const body = note.body();
                    Object.assign(row, snapshot(note, note.container(), body));
                    if (op === "edit" && simple(note, body)) Object.assign(row, {html: body, text: note.plaintext()});
                }
                rows.push(row);
            }
            return JSON.stringify({rows});
        }
        const note = app.notes.byId(args.note_id);
        if (!note.exists() || note.passwordProtected() !== false || note.shared() !== false) return changed;
        const folder = note.container(), source = target(folder), body = note.body();
        const state = snapshot(note, folder, body);
        if (source.shared || source.trashed || Object.keys(state).some(k => args[k] !== state[k])) return changed;
        const matching = folder.notes.whose({id: args.note_id, name: args.title, body,
            modificationDate: new Date(args.modified), passwordProtected: false, shared: false}, exact)[0];
        const editedPrefix = op === "edit" ? body.slice(0, args.offset) + args.new_html : "";
        try {
            if (op === "edit") {
                const end = args.offset + args.old_html.length;
                if (!simple(note, body) || body.slice(args.offset, end) !== args.old_html) return changed;
                matching.body = editedPrefix + body.slice(end);
            } else if (op === "rename") {
                matching.name = args.after;
            } else if (op === "move") {
                const dest = app.folders.byId(args.destination_id);
                if (!dest.exists()) return changed;
                const info = target(dest);
                if (info.shared || info.trashed || info.account_id !== source.account_id || info.folder !== args.after)
                    return changed;
                app.move(matching, {to: dest});
            } else return changed;
        } catch (error) {
            if (error.errorNumber !== -1728) throw error;
            return changed;
        }
        const postBody = note.body(), post = snapshot(note, note.container(), postBody);
        const verified = post.note_id === args.note_id &&
            post.title === (op === "rename" ? args.after : args.title) &&
            post.folder_id === (op === "move" ? args.destination_id : args.folder_id) &&
            post.folder === (op === "move" ? args.after : args.folder) &&
            (op === "edit" ? bodyHash(note.plaintext()) === args.text_hash :
                op === "rename" || post.body_hash === state.body_hash);
        // Notes reimports HTML. Offer undo only if the edited span still starts at its recorded offset.
        const undoable = op !== "edit" || postBody.startsWith(editedPrefix) && simple(note, postBody);
        return JSON.stringify(verified ? {state: post, undoable} : {});
    }
"""


def fixture(args: dict[str, Any], rows: tuple[dict[str, str], ...]) -> dict[str, Any]:
    def folder(row):
        name = row["folder"]
        return {"folder": name, "folder_id": row.get("folder_id", name), "shared": False,
                "trashed": name == "Recently Deleted", "account_id": "fixture"}

    def snapshot(row):
        return {**folder(row), "title": row["title"], "note_id": row["id"],
                "modified": row.get("modified_date", ""), "body_hash": _text_hash(row["body"])}

    folders = {info["folder_id"]: info for info in map(folder, rows)}
    if not args.get("apply") and (destination_id := args.get("destination_id")):
        return {"rows": [folders[destination_id]] if destination_id in folders else []}
    if args.get("destination"):
        return {"rows": [info for info in folders.values() if info["folder"].lower() == args["destination"].lower()]}
    matches = [row for row in rows
               if (row["id"] == args["note_id"] if args.get("note_id") else row["title"].lower() == args["title"].lower())
               and (args.get("apply") or not args.get("folder") or row["folder"].lower() == args["folder"].lower())]
    if not args.get("apply"):
        return {"rows": [{**snapshot(row), "text": row["body"],
                          "html": "<div>" + escape(row["body"]).replace("\n", "<br>") + "</div>"}
                         for row in matches]}
    if len(matches) != 1 or any(snapshot(matches[0])[k] != args[k] for k in _STATE_KEYS):
        return {"changed": True}
    row = matches[0]
    op = args["operation"]
    if op == "edit":
        text, start = row["body"], args["text_offset"]
        updated = text[:start] + args["after"] + text[start + len(args["before"]):]
        if not text.startswith(args["before"], start) or _text_hash(updated) != args["text_hash"]:
            return {"changed": True}
        row["body"] = updated
        row["snippet"] = row["body"][:180]
    elif op == "rename":
        row["title"] = args["after"]
    elif op == "move" and (dest := folders.get(args["destination_id"])) and dest["folder"] == args["after"]:
        row.update(folder=dest["folder"], folder_id=dest["folder_id"])
    else:
        return {"changed": True}
    row["modified_date"] = str(time_ns())
    state = snapshot(row)
    return {"state": {k: state[k] for k in _STATE_KEYS}, "undoable": True}

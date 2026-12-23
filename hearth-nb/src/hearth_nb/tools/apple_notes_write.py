"""Plan local Apple Notes writes and execute them through the shared approval gate."""

from __future__ import annotations

import json
import re
from html import escape
from threading import Lock
from typing import Any

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.approvals_store import APPLE_NOTES_WRITE_ACTION
from hearth_nb.egress_policy import egress_eval_mode_enabled, to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.tools import apple_notes as notes

FLAG = "HEARTH_NB_APPLE_NOTES_WRITE_ENABLED"
_CREATE = re.compile(r"\s*(?:please +)?create +(?:an? +)?(?:new +)?apple note\b", re.I)
_APPEND = re.compile(r"\s*(?:please +)?append to +(?:the +)?apple note\b", re.I)
_FIELD = r'"[^"\r\n]+"|[^":\r\n]+?'
_ARGS = re.compile(
    rf'(?: +(?:titled +|named +)?(?P<title>{_FIELD}))??'
    rf'(?: +in +(?P<folder>{_FIELD}))? *(?:: ?(?P<body>[\s\S]*))?', re.I,
)
_HELP = (
    'Use Create Apple note "Title" in "Folder": text, or '
    'Append to Apple note "Title" in "Folder": text.'
)
_UNCERTAIN = "I couldn't verify the Apple Notes write. Check Notes before trying again."
_UNSAFE_NOTE = "I can only append to unlocked, unshared Apple Notes with simple formatting and no attachments."
_SHARED_FOLDER = "I can't write to a shared Apple Notes folder or one inside it."
_BIDI_CONTROLS = str.maketrans("", "", "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_LOCK = Lock()

_SCRIPT = notes._TRASH_LOOKUP + r"""
function run(argv) {
    const args = JSON.parse(argv[0]);
    const app = Application("com.apple.Notes");
    const trash = recentlyDeletedName();
    const accounts = app.accounts.id();
    const usable = folder => !["Recently Deleted", trash].includes(folder.name());
    function target(folder) {
        const names = [folder.name()];
        let shared = folder.shared() !== false;
        let parent = folder.container();
        while (!accounts.includes(parent.id())) {
            names.unshift(parent.name());
            shared = shared || parent.shared() !== false;
            parent = parent.container();
        }
        names.unshift(parent.name());
        return {folder: names.join(" / "), folder_id: folder.id(), shared};
    }
    function matchesFolder(folder) {
        return usable(folder) && (!args.folder ||
            [folder.name(), target(folder).folder].some(name => name.toLowerCase() === args.folder.toLowerCase()));
    }
    function canAppend(note, body) {
        // Notes reimports HTML on assignment. Embedded objects and structured
        // blocks (including checklists) cannot safely round-trip this way.
        return note.shared() === false &&
            note.attachments().length === 0 && typeof body === "string" &&
            !/(?:\ufffc|&#(?:65532|x[fF][fF][fF][cC]);)/.test(body) &&
            !body.replace(/<\/?(?:div|p|br|span|font|b|strong|i|em|u|s|strike)(?:\s+(?:style|face|size|color)="[^"<>]*")*\s*\/?>/gi, "").includes("<");
    }
    function bodyHash(body) {
        ObjC.bindFunction("CC_SHA256", ["void *", ["void *", "unsigned int", "void *"]]);
        const data = $(body).dataUsingEncoding($.NSUTF8StringEncoding);
        const digest = $.NSMutableData.dataWithLength(32);
        $.CC_SHA256(data.bytes, data.length, digest.mutableBytes);
        return ObjC.unwrap(digest.base64EncodedStringWithOptions(0));
    }
    if (args.apply) {
        const folder = app.folders.byId(args.folder_id);
        if (!folder.exists() || folder.id() !== args.folder_id || !usable(folder)) {
            return JSON.stringify({changed: true});
        }
        const destination = target(folder);
        if (destination.shared) return JSON.stringify({shared: true});
        if (destination.folder !== args.folder) return JSON.stringify({changed: true});
        if (args.operation === "create") {
            folder.notes.push(app.Note({name: args.title, body: args.html}));
        } else {
            const note = app.notes.byId(args.note_id);
            if (!note.exists() || note.id() !== args.note_id ||
                note.name() !== args.title || note.container().id() !== args.folder_id) {
                return JSON.stringify({changed: true});
            }
            if (note.passwordProtected() !== false) return JSON.stringify({unsafe: true});
            const body = note.body();
            if (!canAppend(note, body)) return JSON.stringify({unsafe: true});
            const current = target(folder);
            if (current.shared) return JSON.stringify({shared: true});
            const modified = note.modificationDate();
            if (bodyHash(body) !== args.body_hash || modified.getTime() !== args.modified || current.folder !== args.folder) {
                return JSON.stringify({changed: true});
            }
            // Keep the predicate in the set event's object specifier. Resolving
            // it with a separate get would reopen the race with edits in Notes.
            const matching = folder.notes.whose({id: args.note_id, name: args.title, body,
                modificationDate: modified, passwordProtected: false, shared: false},
                {considering: ["case", "diacriticals", "white space", "hyphens", "punctuation"]});
            try {
                matching[0].body = body + args.html;
            } catch (error) {
                if (error.errorNumber !== -1728) throw error;
                return JSON.stringify({changed: true});
            }
        }
        return JSON.stringify({written: true});
    }
    const rows = [];
    if (args.operation === "create") {
        const folders = args.folder ? app.folders() : [app.defaultAccount().defaultFolder()];
        for (const folder of folders) {
            if (matchesFolder(folder)) rows.push(target(folder));
        }
    } else {
        const candidates = args.note_id ? [app.notes.byId(args.note_id)] :
            app.notes.whose({name: args.title})();
        for (const note of candidates) {
            if (!note.exists()) continue;
            const folder = note.container();
            if (!matchesFolder(folder)) continue;
            const row = {...target(folder), title: note.name(), note_id: note.id()};
            row.locked = note.passwordProtected() !== false || note.shared() !== false;
            if (!row.locked && !row.shared) {
                row.modified = note.modificationDate().getTime();
                row.body_hash = bodyHash(note.body());
            }
            rows.push(row);
        }
    }
    return JSON.stringify({rows: rows});
}
"""


def notes_write_enabled() -> bool:
    return flag_env_value(FLAG)


def notes_write_request(text: str) -> dict[str, str] | str | None:
    if not notes_write_enabled():
        return None
    create = _CREATE.match(text)
    prefix = create or _APPEND.match(text)
    if prefix is None:
        return None
    if len(text) > 3500:
        return "Use a shorter Apple Notes request so the full text fits in the approval."
    tail = text[prefix.end():]
    by_id = not create and re.match(r" +id(?= +)", tail, re.I)
    match = _ARGS.fullmatch(tail[by_id.end():] if by_id else tail)
    if not match:
        return _HELP
    title, folder = ((match[key] or "").strip().removeprefix('"').removesuffix('"') for key in ("title", "folder"))
    body = match["body"] or ""
    if not create and (not title or not body.strip()):
        return _HELP
    if any(ord(char) < 32 and char not in "\n\t" for char in title + folder + body):
        return "Use displayable text in the Apple Notes request."
    request = {"operation": "create" if create else "append", "title": title or "Untitled", "folder": folder, "body": body}
    if by_id:
        request["note_id"] = title
    return request


def notes_write_summary(plan: dict[str, Any]) -> str:
    operation = "Create" if plan["operation"] == "create" else "Append to"
    fields = [("Folder", plan["folder"]), ("Title", plan["title"]), ("Text", plan["body"])]
    if plan.get("note_id"):
        fields.insert(2, ("Note ID", plan["note_id"]))
    rendered = "\n".join(f"{label} = {json.dumps(value.translate(_BIDI_CONTROLS), ensure_ascii=False)}" for label, value in fields)
    rendered = rendered.replace("’", r"\u2019").replace("‘", r"\u2018")
    summary = f"{operation} an Apple note\n{rendered}"
    if (len(summary.encode("utf-16-le")) > 6000 or sanitize_assistant_reply(summary) != summary
            or any(redact_credentials(value) != value for _, value in fields)
            or redact_credentials(summary) != summary):
        raise notes.NotesError("I couldn't show the full Apple Notes plan safely. Use shorter text without secrets or hidden markup.")
    return summary


def _bridge(args: dict[str, Any]) -> Any:
    if notes._TEST_NOTES_ROWS is not None:
        return _fixture(args)
    if egress_eval_mode_enabled():
        raise notes.NotesError("The Apple Notes fixture is unavailable.")
    return notes._invoke_live(_SCRIPT, args, unavailable=_UNCERTAIN if args.get("apply") else notes.UNAVAILABLE)


def _fixture(args: dict[str, Any]) -> dict[str, Any]:
    if notes._TEST_NOTES_PERMISSION != "granted":
        raise notes.NotesError(notes._notes_denied_copy())
    rows = notes._TEST_NOTES_ROWS or ()
    folder = args["folder"]
    if args.get("apply"):
        if args["operation"] == "create":
            notes.set_apple_notes_fixture_for_tests((*rows, {
                "id": args["action_id"], "title": args["title"], "folder": folder, "body": args["body"],
            }))
        else:
            row = next((row for row in rows if row["id"] == args["note_id"]), None)
            if not row or row["title"] != args["title"] or row["folder"] != folder:
                return {"changed": True}
            row["body"] += "\n" + args["body"]
            row["snippet"] = row["body"][:180]
        return {"written": True}
    if args["operation"] == "create":
        folders = {"Notes", *(row["folder"] for row in rows)}
        return {"rows": [{"folder": name, "folder_id": name} for name in sorted(folders)
                         if name.lower() == (folder or "Notes").lower()]}
    return {"rows": [
        {"note_id": row["id"], "title": row["title"], "folder": row["folder"], "folder_id": row["folder"]}
        for row in rows
        if (row["id"] == args["note_id"] if args.get("note_id") else row["title"].lower() == args["title"].lower())
        and (not folder or row["folder"].lower() == folder.lower())
    ]}


def register_notes_write_executor(gate: ApprovalGate) -> None:
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active

    def execute(plan: dict[str, Any]) -> str:
        if not notes_write_enabled() or scheduled_run_active():
            return "Apple Notes writes are unavailable in this turn."
        try:
            notes_write_summary(plan)
            text = plan["body"]
            if plan["operation"] == "create":
                text = plan["title"] + ("\n" + text if text else "")
            html = '<div style="white-space:pre-wrap">' + escape(text).replace("\n", "<br>") + "</div>"
            with _LOCK:
                result = _bridge({**plan, "apply": True, "html": html})
            if result.get("written") is True:
                return "Created the Apple note." if plan["operation"] == "create" else "Appended to the Apple note."
            if result.get("changed"):
                return "The Apple Notes target changed. Request a new approval."
            if result.get("shared"):
                return _SHARED_FOLDER
            if result.get("unsafe"):
                return _UNSAFE_NOTE
        except notes.NotesError as exc:
            return str(exc)
        return _UNCERTAIN

    gate.register_executor(APPLE_NOTES_WRITE_ACTION, execute)


async def request_notes_write(
    request: dict[str, str] | str, *, gate: ApprovalGate, chat_id: str, user_id: str | None,
) -> str:
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active
    from hearth_nb.send_turn import in_media_caption_turn

    if not user_id or scheduled_run_active() or in_media_caption_turn():
        return "Request Apple Notes changes in a text message from a verified sender."
    if isinstance(request, str):
        return request
    try:
        lookup = {key: value for key, value in request.items() if key != "body"}
        rows = (await to_thread_with_context(_bridge, lookup))["rows"]
        if not rows:
            return "I couldn't find that Apple Notes folder or note."
        if len(rows) > 1:
            if request["operation"] == "create":
                return sanitize_assistant_reply(redact_credentials(
                    "Multiple Apple Notes folders match. Use the full folder path.\n" +
                    "\n".join(repr(row["folder"]) for row in rows[:10])
                ))
            return sanitize_assistant_reply(redact_credentials(
                'Multiple Apple Notes match. Specify the folder or use Append to Apple note ID "id": text.\n' +
                "\n".join(f"{row['folder']!r} — ID {json.dumps(row['note_id'])}" for row in rows[:10])
            ))
        target = rows[0]
        if target.pop("shared", False):
            return _SHARED_FOLDER
        if target.pop("locked", False):
            return _UNSAFE_NOTE
        plan = {**request, **target}
        summary = notes_write_summary(plan)
    except notes.NotesError as exc:
        return str(exc)
    except (KeyError, TypeError, ValueError):
        return notes.UNAVAILABLE

    register_notes_write_executor(gate)
    return gate.request(
        chat_id, action_type=APPLE_NOTES_WRITE_ACTION, impact=ImpactTag.OUTBOUND,
        summary=summary, payload=plan, user_id=user_id,
    )

"""Plan local Apple Notes writes and execute them through the shared approval gate."""
import json
import re
from html import escape
from pathlib import Path
from typing import Any

from nanobot.channels.telegram.runtime import TELEGRAM_MAX_MESSAGE_LEN, TelegramChannel

from hearth_nb.approvals import ApprovalGate, ImpactTag, _approval_prompt_text
from hearth_nb.approvals_store import APPLE_NOTES_WRITE_ACTION
from hearth_nb.egress_policy import egress_eval_mode_enabled, to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.tools import apple_notes as notes
from hearth_nb.action_journal import undo_enabled
from hearth_nb.tools import apple_notes_edit as edit
from hearth_nb.undo_writes import record_apple_notes_write, write_undo_lock

FLAG = "HEARTH_NB_APPLE_NOTES_WRITE_ENABLED"
_CREATE = re.compile(r"\s*(?:please +)?create +(?:an? +)?(?:new +)?apple note\b", re.I)
_APPEND = re.compile(r"\s*(?:please +)?append to +(?:the +)?apple note\b", re.I)
_FIELD = r'"[^"\r\n]+"|[^":\r\n]+?'
_ARGS = re.compile(rf'(?: +(?:titled +|named +)?(?P<title>{_FIELD}))??'
                   rf'(?: +in +(?P<folder>{_FIELD}))? *(?:: ?(?P<body>[\s\S]*))?', re.I)
_HELP = 'Use Create Apple note "Title" in "Folder": text, or Append to Apple note "Title" in "Folder": text.'
_UNCERTAIN = "I couldn't verify the Apple Notes write. Check Notes before trying again."
_UNSAFE_NOTE = "I can only append to unlocked, unshared Apple Notes with simple formatting and no attachments."
_SHARED_FOLDER = "I can't write to a shared Apple Notes folder or one inside it."
_BIDI_CONTROLS = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
_BIDI_ESCAPES = {codepoint: f"\\u{codepoint:04x}" for codepoint in map(ord, _BIDI_CONTROLS)}
PREVIEW_UNAVAILABLE = "I couldn't show the full Apple Notes plan safely. Use shorter text without secrets or hidden markup."

_SCRIPT = notes._TRASH_LOOKUP + r"""function run(argv) {
    const args = JSON.parse(argv[0]);
    const app = Application("com.apple.Notes");
    const trash = recentlyDeletedName();
    const accounts = app.accounts.id();
    const usable = folder => !["Recently Deleted", trash].includes(folder.name());
    function target(folder) {
        const names = [folder.name()];
        let shared = folder.shared() !== false;
        let trashed = !usable(folder);
        let parent = folder.container();
        while (!accounts.includes(parent.id())) {
            names.unshift(parent.name());
            shared = shared || parent.shared() !== false;
            trashed = trashed || !usable(parent);
            parent = parent.container();
        }
        return {folder: [parent.name(), ...names].join(" / "), folder_id: folder.id(), shared,
            trashed, account_id: parent.id()};
    }
    const matchesFolder = folder => usable(folder) && (!args.folder ||
        [folder.name(), target(folder).folder].some(name => name.toLowerCase() === args.folder.toLowerCase()));
    // Notes reimports HTML on assignment, which can damage objects and checklists.
    const canAppend = (note, body) => note.shared() === false &&
        note.attachments().length === 0 && typeof body === "string" &&
        !/(?:\ufffc|&#(?:65532|x[fF][fF][fF][cC]);)/.test(body) &&
        !body.replace(/<\/?(?:div|p|br|span|font|b|strong|i|em|u|s|strike)(?:\s+(?:style|face|size|color)="[^"<>]*")*\s*\/?>/gi, "").includes("<");
    let hashBound = false;
    function bodyHash(body) {
        if (!hashBound) {
            ObjC.bindFunction("CC_SHA256", ["void *", ["void *", "unsigned int", "void *"]]);
            hashBound = true;
        }
        const data = $(body).dataUsingEncoding($.NSUTF8StringEncoding);
        const digest = $.NSMutableData.dataWithLength(32);
        $.CC_SHA256(data.bytes, data.length, digest.mutableBytes);
        return ObjC.unwrap(digest.base64EncodedStringWithOptions(0));
    }
""" + edit.SCRIPT + """
    if (args.apply || args.undo) {
        const folder = app.folders.byId(args.folder_id);
        const changed = JSON.stringify({changed: true});
        if (!folder.exists() || folder.id() !== args.folder_id || !usable(folder)) return changed;
        const destination = target(folder);
        if (destination.shared) return JSON.stringify({shared: true});
        if (destination.folder !== args.folder) return changed;
        if (args.operation === "create") {
            folder.notes.push(app.Note({name: args.title, body: args.html}));
        } else {
            const note = app.notes.byId(args.note_id);
            if (!note.exists() || note.id() !== args.note_id || note.name() !== args.title ||
                note.container().id() !== args.folder_id) return changed;
            if (note.passwordProtected() !== false) return JSON.stringify({unsafe: true});
            const body = note.body();
            if (!canAppend(note, body)) return JSON.stringify({unsafe: true});
            const current = target(folder);
            if (current.shared) return JSON.stringify({shared: true});
            const modified = note.modificationDate();
            if (bodyHash(body) !== args.body_hash || (!args.undo && modified.getTime() !== args.modified) ||
                current.folder !== args.folder) return changed;
            // Keep the predicate in the set event so concurrent edits invalidate it.
            const matching = folder.notes.whose({id: args.note_id, name: args.title, body,
                modificationDate: modified, passwordProtected: false, shared: false},
                {considering: ["case", "diacriticals", "white space", "hyphens", "punctuation"]});
            try {
                matching[0].body = args.undo ? args.previous_body : body + args.html;
            } catch (error) {
                if (error.errorNumber !== -1728) throw error;
                return changed;
            }
            if (args.undo) return JSON.stringify({written: note.body() === args.previous_body});
            if (args.capture_undo) {
                try {
                    const desired = body + args.html;
                    if (note.body() === desired) {
                        return JSON.stringify({written: true, inverse: {previous_body: body,
                            body_hash: bodyHash(desired)}});
                    }
                } catch (_) {} // A failed read-back only disables the inverse.
            }
        }
        return JSON.stringify({written: true});
    }
    if (args.operation === "create") {
        const folders = args.folder ? app.folders() : [app.defaultAccount().defaultFolder()];
        return JSON.stringify({rows: folders.filter(matchesFolder).map(target)});
    }
    const rows = [];
    const candidates = args.note_id ? [app.notes.byId(args.note_id)] : app.notes.whose({name: args.title})();
    for (const note of candidates) {
        if (!note.exists()) continue;
        const folder = note.container();
        if (!matchesFolder(folder)) continue;
        const row = {...target(folder), title: note.name(), note_id: note.id()};
        row.locked = note.passwordProtected() !== false || note.shared() !== false;
        if (!row.locked && !row.shared) Object.assign(row, {
            modified: note.modificationDate().getTime(), body_hash: bodyHash(note.body()),
        });
        rows.push(row);
    }
    return JSON.stringify({rows});
}
"""


def notes_write_request(text: str) -> dict[str, str] | str | None:
    if not flag_env_value(FLAG):
        return None
    if (request := edit.parse(text)) is not None:
        return request
    if not (prefix := (create := _CREATE.match(text)) or _APPEND.match(text)):
        return None
    tail = text[prefix.end():]
    by_id = not create and re.match(r" +id(?= +)", tail, re.I)
    if not (match := _ARGS.fullmatch(tail[by_id.end():] if by_id else tail)):
        return _HELP
    title, folder = ((match[key] or "").strip().removeprefix('"').removesuffix('"') for key in ("title", "folder"))
    body = match["body"] or ""
    if not create and (not title or not body.strip()):
        return _HELP
    if any(ord(char) < 32 and char not in "\n\t" for char in title + folder + body):
        return "Use displayable text in the Apple Notes request."
    request = {"operation": "create" if create else "append", "title": title or "Untitled", "folder": folder, "body": body}
    return {**request, "note_id": title} if by_id else request


_UNDO_SIDE_MAX = 900


def _shorten(value: str) -> str:
    if len(value) <= _UNDO_SIDE_MAX:
        return value
    return f"{value[:_UNDO_SIDE_MAX]}… [{len(value) - _UNDO_SIDE_MAX} more characters; all of it is restored]"


def notes_write_summary(plan: dict[str, Any]) -> str:
    operation = "Create" if plan["operation"] == "create" else "Append to"
    fields = [("Folder", plan["folder"]), ("Title", plan["title"]), ("Text", plan.get("body", ""))]
    if plan.get("note_id"):
        fields.insert(2, ("Note ID", plan["note_id"]))
    if plan.get("organize"):
        operation = "Undo change to" if plan.get("undo_id") else plan["operation"].capitalize()
        fields = fields[:3] + [("Before", plan["before"]), ("After", plan["after"])]
    if plan.get("organize") and plan.get("undo_id"):
        # HEA-478: an undo restores a state the user already saw, so a long before/after is shown shortened.
        fields = [(label, _shorten(value) if label in ("Before", "After") else value) for label, value in fields]
    lines = (f"{label} = {json.dumps(value, ensure_ascii=False).translate(_BIDI_ESCAPES)}" for label, value in fields)
    summary = "\n".join([f"{operation} an Apple note", *lines]).replace("’", r"\u2019").replace("‘", r"\u2018")
    if (sanitize_assistant_reply(summary) != summary
            or any(redact_credentials(value) != value for _, value in fields) or redact_credentials(summary) != summary):
        raise notes.NotesError(PREVIEW_UNAVAILABLE)
    return summary


def notes_approval_fits(text: str, buttons: list[list[str]] | None = None) -> bool:
    suffix = "\n\n" + TelegramChannel._buttons_as_text(buttons) if buttons else ""
    return len(text) + len(suffix) <= TELEGRAM_MAX_MESSAGE_LEN


def _checked_summary(plan: dict[str, Any]) -> str:
    summary = notes_write_summary(plan)
    # ApprovalsStore issues 32-character IDs (token_urlsafe(24)).
    prompt = _approval_prompt_text(ImpactTag.OUTBOUND, summary, replaced_summary=None, approval_id="x" * 32)
    if not notes_approval_fits(prompt):
        raise notes.NotesError(PREVIEW_UNAVAILABLE)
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
    if args.get("organize"):
        return edit.fixture(args, rows)
    folder = args["folder"]
    undo = args.get("undo")
    if args.get("apply") or undo:
        if args["operation"] == "create":
            created = {"id": args["action_id"], "title": args["title"], "folder": folder, "body": args["body"]}
            notes.set_apple_notes_fixture_for_tests((*rows, created))
        else:
            row = next((row for row in rows if row["id"] == args["note_id"]), None)
            if not row or row["title"] != args["title"] or row["folder"] != folder:
                return {"changed": True}
            previous = row["body"]
            if undo and previous != args["expected_body"]:
                return {"changed": True}
            row["body"] = args["previous_body"] if undo else previous + "\n" + args["body"]
            row["snippet"] = row["body"][:180]
            if args.get("capture_undo"):
                return {"written": True, "inverse": {"previous_body": previous, "expected_body": row["body"]}}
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


def undo_notes_append(inverse: dict[str, Any]) -> bool | None:
    if not flag_env_value(FLAG) or scheduled_run_active():
        return False
    try:
        with write_undo_lock:
            result = _bridge({**inverse, "operation": "append", "undo": True})
            written = result.get("written")
            return None if written is False else written is True
    except notes.NotesError:
        return None


def register_notes_write_executor(gate: ApprovalGate, *, data_dir: Path | None = None) -> None:
    if data_dir is None:
        data_dir = getattr(gate, "_notes_write_data_dir", None)
    else:
        gate._notes_write_data_dir = data_dir

    def execute(plan: dict[str, Any]) -> str:
        if not flag_env_value(FLAG) or scheduled_run_active() or (plan.get("organize") and not edit.enabled()):
            return "Apple Notes writes are unavailable in this turn."
        if (required_flag := plan.get("required_flag")) and not flag_env_value(required_flag):
            return "Apple Notes writes are unavailable in this turn."
        try:
            notes_write_summary(plan)
            if plan.get("organize"):
                store = gate._approval_store_for(APPLE_NOTES_WRITE_ACTION)
                if store is None:
                    return "I couldn't access the Apple Notes approval record."
                with write_undo_lock:
                    return edit.apply(plan, _bridge, store, _checked_summary)
            text = plan["body"]
            if plan["operation"] == "create":
                text = plan["title"] + ("\n" + text if text else "")
            html = '<div style="white-space:pre-wrap">' + escape(text).replace("\n", "<br>") + "</div>"
            capture_undo = undo_enabled()
            with write_undo_lock:
                result = _bridge({**plan, "apply": True, "html": html, "capture_undo": capture_undo})
                if result.get("written") is True:
                    if capture_undo and data_dir is not None:
                        inverse = result.get("inverse")
                        if inverse and redact_credentials(inverse["previous_body"]) == inverse["previous_body"]:
                            inverse = {**{key: plan[key] for key in ("title", "folder", "folder_id", "note_id")}, **inverse}
                        else:
                            inverse = None
                        record_apple_notes_write(
                            str(plan.get("_hearth_chat_id") or ""),
                            {"title": plan["title"], "operation": plan["operation"]},
                            inverse,
                            str(plan.get("action_id") or ""),
                            data_dir=data_dir,
                        )
                    return "Created the Apple note." if plan["operation"] == "create" else "Appended to the Apple note."
            for status, message in (("changed", "The Apple Notes target changed. Request a new approval."),
                                    ("shared", _SHARED_FOLDER), ("unsafe", _UNSAFE_NOTE)):
                if result.get(status):
                    return message
        except notes.NotesError as exc:
            return str(exc)
        return _UNCERTAIN

    gate.register_executor(APPLE_NOTES_WRITE_ACTION, execute)


async def request_notes_write(
    request: dict[str, str] | str, *, gate: ApprovalGate, chat_id: str, user_id: str | None, data_dir: Path | None = None, photo_save: bool = False,
    required_flag: str | None = None,
) -> str:
    if not user_id or scheduled_run_active() or in_media_caption_turn():
        return "Request Apple Notes changes in a text message from a verified sender."
    if isinstance(request, str):
        return request
    try:
        if request["operation"] in edit.OPERATIONS | {"undo"}:
            if not edit.enabled():
                return "Apple Notes edits are disabled."
            plan = await to_thread_with_context(
                edit.plan, request, _bridge, gate._approval_store_for(APPLE_NOTES_WRITE_ACTION), str(chat_id), user_id,
            )
            return _request_approval(plan, _checked_summary(plan), gate, chat_id, user_id, data_dir=data_dir, photo_save=photo_save)
        rows = (await to_thread_with_context(_bridge, {key: value for key, value in request.items() if key != "body"}))["rows"]
        if not rows:
            return "I couldn't find that Apple Notes folder or note."
        if len(rows) > 1:
            if request["operation"] == "create":
                hint = "Multiple Apple Notes folders match. Use the full folder path."
                choices = [repr(row["folder"]) for row in rows[:10]]
            else:
                hint = 'Multiple Apple Notes match. Specify the folder or use Append to Apple note ID "id": text.'
                choices = [f"{row['folder']!r} — ID {json.dumps(row['note_id'])}" for row in rows[:10]]
            return sanitize_assistant_reply(redact_credentials("\n".join([hint, *choices])))
        target = rows[0]
        if target.pop("shared", False):
            return _SHARED_FOLDER
        if target.pop("locked", False):
            return _UNSAFE_NOTE
        plan = {**request, **target}
        if required_flag:
            plan["required_flag"] = required_flag
        summary = _checked_summary(plan)
    except notes.NotesError as exc:
        return sanitize_assistant_reply(redact_credentials(str(exc)))
    except (KeyError, TypeError, ValueError):
        return notes.UNAVAILABLE
    return _request_approval(plan, summary, gate, chat_id, user_id, data_dir=data_dir, photo_save=photo_save)


def _request_approval(plan: dict[str, Any], summary: str, gate: ApprovalGate, chat_id: str, user_id: str, *, data_dir: Path | None = None, photo_save: bool = False) -> str:
    register_notes_write_executor(gate, data_dir=data_dir)
    return gate.request(chat_id, action_type=APPLE_NOTES_WRITE_ACTION, impact=ImpactTag.OUTBOUND,
                        summary=summary, payload=plan, user_id=user_id, photo_save=photo_save)

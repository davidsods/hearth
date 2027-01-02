"""Save a readable copy of what the person has stored in Hearth, after a yes (HEA-543).

One dated ZIP in Hearth's files folder on this Mac: Markdown to read, JSON for other programs, and a
manifest with counts. It is never sent anywhere, Telegram included, because it holds everything at once.

``SECTIONS`` names every column that leaves the database. ``NOT_EXPORTED`` names every table that
stays behind, with the reason, so a new table fails a test until someone decides about it.
"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import re
import sqlite3
import stat
import zipfile
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import DATA_EXPORT_ACTION
from hearth_nb.documents.files import safe_file_key
from hearth_nb.flags import flag_env_value
from hearth_nb.notebook.store import contains_secret
from hearth_nb.pdf_toolkit import _write_new
from hearth_nb.quiet_hours import describe_window
from hearth_nb.saved_articles import _owner as library_owner
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.store.db import resolve_hearth_db_path

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_DATA_EXPORT_ENABLED"
TOOL_NAME = "data_export"
FORMAT_VERSION = 1
HIDDEN = "(left out: this looked like a password or a bank card)"
_TIMEOUT_S = 120


@dataclass(frozen=True)
class Section:
    key: str
    title: str
    table: str
    columns: tuple[str, ...]
    where: str = ""  # uses :chat, :user or :owner
    order: str = "rowid"
    label: str = ""  # the column that heads each entry
    group: str = ""  # the column entries are grouped under
    database: str = "hearth"


# Notes, people and preferences belong to no chat: "what do you remember" already shows them all.
SECTIONS = (
    Section("preferences", "Things you told Hearth to remember", "preferences", ("key", "value", "updated_at"), order="key", label="key"),
    Section("notes", "Notes", "notes", ("body", "created_at", "updated_at"), "status='active'", "id"),
    Section("people", "People", "people", ("name", "relationship", "how_you_know", "preferences", "phone", "address", "created_at", "updated_at"),
            "status='active' AND contacts_only=0", "name", "name"),
    Section("lists", "Lists", "list_items", ("list_label", "item_text", "due_date", "due_at", "checked_at", "created_at"), "chat_id=:chat", "list_key, id", "item_text", "list_label"),
    Section("reminders", "Reminders", "reminders", ("text", "due_at_utc", "tz", "status", "repeats", "created_at"), "chat_id=:chat", "due_at_utc", "text"),
    Section("important_dates", "Birthdays and important dates", "important_dates", ("name", "kind", "day", "lead", "tz"), "chat_id=:chat", "day", "name"),
    Section("goals", "Goals", "goals", ("title", "step", "due", "weekly"), "chat_id=:chat", "id", "title"),
    Section("open_items", "Open questions and promises", "follow_through_items", ("title", "closed", "snoozed_until", "remind_at"),
            "chat=:chat AND user_id=:user", "id", "title"),
    Section("scheduled_tasks", "Scheduled tasks and routines", "scheduled_jobs", ("request_text", "schedule_text", "cron_expr", "tz", "created_at_ms", "paused_until_ms"),
            "chat_id=:chat", "created_at_ms", "request_text"),
    Section("briefing", "Daily briefing time", "briefing_schedule", ("hour", "minute", "tz", "enabled"), "chat_id=:chat"),
    Section("page_watches", "Web pages being watched", "page_watches", ("url", "kind", "value", "schedule", "interval_min"), "chat_id=:chat", "id", "url"),
    Section("alerts", "Alerts you asked for", "event_triggers", ("kind", "sender", "topic", "minutes", "folder", "paused"), "chat_id=:chat", "id"),
    Section("quiet_hours", "Quiet hours", "quiet_hours", ("windows",), "chat_id=:chat"),
    Section("bookmarks", "Saved pages", "saved_articles", ("title", "url", "tags", "note", "saved_at", "body"), "owner=:owner", "saved_at, id", "title"),
    Section("packages", "Tracked packages", "packages", ("number", "watching", "state", "since"), "chat_id=:chat", "number", "number", database="packages"),
    Section("bills", "Subscriptions and bills", "recurring_bills", ("name", "amount", "currency", "every", "unit", "due_on", "status", "how_to_cancel", "note"),
            "chat_id=:chat", "name_key", "name"),
    Section("upkeep", "Maintenance log", "upkeep_log", ("item", "said", "category", "done_on", "odometer", "distance_unit", "every", "unit", "every_distance", "note"),
            "chat_id=:chat", "done_on DESC, id DESC", "item"),
    Section("purchases", "Saved receipts and warranties", "purchases", ("item", "shop", "bought_on", "price", "currency", "return_by", "covered_until", "receipt_path"),
            "chat_id=:chat", "bought_on DESC, id DESC", "item"),
    Section("skills", "Skills", "skills", ("name", "description", "status", "instructions_md", "created_at"), order="name", label="name"),
    Section("mac_checks", "Early-meeting checks", "mac_checks", ("state", "at", "before"),
            "chat=:chat AND json_extract(body, '$.state') IN ('on', 'paused')"),
    Section("mac_weekday_reminders", "Weekday reminders", "mac_weekday_reminders", ("at", "task"),
            "chat=:chat AND json_extract(body, '$.state')='confirmed'"),
)
_MAC_CHECK_SECTIONS = frozenset({"mac_checks", "mac_weekday_reminders"})
_MAC_TRANSCRIPT = Section("mac_transcript", "Selected Mac chat", "", ("role", "text"), label="role")

# A column that is worked out rather than stored under that name.
_WORKED_OUT = {
    ("reminders", "repeats"): "(SELECT description FROM reminder_recurrence WHERE reminder_id=reminders.id)",
    **{(section.table, column): f"json_extract(body, '$.{column}')"
       for section in SECTIONS if section.key in _MAC_CHECK_SECTIONS for column in section.columns},
}

_CHAT = "chat history and unfinished work, which this export doesn't cover"
_INTERNAL = "Hearth's own bookkeeping"
_COPY = "a temporary copy of something kept elsewhere"
NOT_EXPORTED = {
    **dict.fromkeys(("messages", "sessions", "session_archives", "session_archives_v4", "history_entries", "history_heads", "history_turns", "checkpoints", "pending_inputs", "offer_requests"), _CHAT),
    **dict.fromkeys(("approvals", "pending_approvals", "pending_notebook_confirmations", "action_journal", "undo_turn_log", "file_organize_by_approval", "hearth_schema_version",
                     "storage_meta", "skill_allowlist", "reminder_recurrence", "goal_turns", "follow_through_user_turns", "follow_through_responses",
                     "event_seen", "ideas_off", "idle_control", "idle_jobs", "routine_runs", "meal_grocery_turns", "proactive_outcomes", "knowledge_contacts_seen",
                     "calendar_write_by_approval", "apple_reminders_by_approval", "outbound_send_delivery_claims", "outbound_send_delivery_tokens", "outbound_send_keys",
                     "nudges", "nudge_mail", "nudge_seen", "nudges_off", "offers_made", "offers_off", "quiet_held", "quiet_claims", "quiet_reports",
                     "mac_check_updates", "mac_check_runs", "mac_check_beat", "events", "spans", "turns"), _INTERNAL),
    **dict.fromkeys(("thread_documents", "thread_photos", "research_turn_cache", "indexed_file", "indexed_folder", "indexed_passage", "drafts", "hearth_calendar_events"), _COPY),
}

_COPY_OF = r"(?:a|an|the)\s+(?:full\s+|complete\s+|local\s+)?(?:copy|export|backup|archive|zip(?:\s+file)?)\s+(?:of|with)"
_ALL = r"(?:(?:all|everything|every\s+(?:bit|piece)|a\s+copy)\s+)?(?:of\s+)?(?:the\s+)?"
_DATA = r"(?:data|information|info|stuff|memory|memories|content)"
_MINE = (
    rf"(?:my\s+(?:entire\s+|whole\s+|full\s+)?hearth\s+(?:{_DATA}|account|archive)|(?:my\s+)?{_DATA}\s+(?:from|in|out\s+of)\s+hearth|"
    rf"(?:{_DATA}\s+)?(?:that\s+)?(?:you|hearth)(?:['’]ve|\s+have|\s+has)?\s+(?:(?:got|saved|stored|kept|know|knows|have|has|remember)\s*)?(?:on|about|for)\s+me|"
    rf"(?:my|of\s+my)\s+{_DATA})"
)
_ASK = r"^\W*(?:(?:hi|hey|hello|ok|okay|hearth|please|can\s+you|could\s+you|would\s+you|i\s+want\s+(?:you\s+)?to|i['’]d\s+like\s+(?:you\s+)?to|let['’]s)\b[\s,]*)*"
_EXPORT = r"(?:export|back\s*up|download|archive|zip(?:\s+up)?)"
_MAKE = r"(?:export|save|give\s+me|make(?:\s+me)?|create|get\s+me|download)"
_TAIL = r"(?:\s+(?:please|now|to\s+(?:a\s+)?(?:zip|file|folder|zip\s+file)|as\s+(?:a\s+)?zip(?:\s+file)?|(?:in|into)\s+(?:a\s+)?zip(?:\s+file)?|on\s+(?:this|my)\s+mac|locally))*\W*$"
_REQUEST = (
    re.compile(_ASK + _EXPORT + r"\s+" + _ALL + _MINE + _TAIL, re.I),
    re.compile(_ASK + _MAKE + r"\s+" + _COPY_OF + r"\s+" + _ALL + _MINE + _TAIL, re.I),
    re.compile(_ASK + r"(?:export|back\s*up)\s+(?:all\s+of\s+)?hearth" + _TAIL, re.I),
)
_HOW = re.compile(
    r"^\W*(?:how\s+(?:do|can|would)\s+i|can\s+i|is\s+there\s+a\s+way\s+to|am\s+i\s+able\s+to)\s+(?P<rest>.+)$", re.I | re.S
)
HOW_REPLY = (
    'Say "export all my Hearth data". I\'ll show you what would go in and ask first, then save a ZIP on this Mac '
    "that you can open and read."
)
PRIVATE_CHAT = "I only export your data when you ask in our private chat. Nothing was saved."
EMPTY = "You don't have anything saved in Hearth yet, so there is nothing to export."

_SECRET_LABEL = re.compile(r"(?<![a-z])(?:pass(?:word|code|phrase|wd)?|pin(?:[\s_-]?(?:code|number))?|token|secret|cvv|api[\s_-]?key|private[\s_-]?key|recovery[\s_-]?(?:code|key)|ssn)(?![a-z])", re.I)
_SECRET_ENV = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|PRIVATE_?KEY", re.I)
_NUMBER = re.compile(r"[\d.,\s]*")
_TIMES = frozenset({"due", "snoozed_until", "remind_at", "created_at_ms", "paused_until_ms", "since"})
_YES_NO = frozenset({"weekly", "closed", "enabled", "watching", "paused"})
_NAMES = {
    "item_text": "item", "list_label": "list", "due_at_utc": "due", "tz": "time_zone", "request_text": "task", "schedule_text": "schedule", "cron_expr": "cron",
    "created_at_ms": "created_at", "paused_until_ms": "paused_until", "interval_min": "every_minutes", "instructions_md": "instructions", "lead": "remind_days_before", "windows": "when", "minutes": "minutes_before", "body": "text",
}


def enabled() -> bool:
    return flag_env_value(FLAG)


def operation(text: str) -> str | None:
    """``export``, ``how``, or None when the message is for something else."""
    text = text.strip()
    if len(text) > 200 or "\n" in text:
        return None
    if any(pattern.match(text) for pattern in _REQUEST):
        return "export"
    how = _HOW.match(text)
    return "how" if how and any(pattern.match(how["rest"]) for pattern in _REQUEST) else None


def should_run(ctx: TurnContext) -> bool:
    return bool(enabled() and ctx.user_id and not scheduled_run_active() and operation(ctx.user_text))


# ---------------------------------------------------------------- reading


def _secret_values() -> tuple[str, ...]:
    """Secrets in the settings Hearth runs with, whatever they look like."""
    values = {value.strip() for name, value in os.environ.items() if _SECRET_ENV.search(name)}
    return tuple(sorted((value for value in values if len(value) >= 8 and not _NUMBER.fullmatch(value)), key=len, reverse=True))


def _clean(value: Any, secrets: tuple[str, ...]) -> Any:
    if not isinstance(value, str):
        return value
    for secret in secrets:
        value = value.replace(secret, "<REDACTED>")
    return redact_credentials(value)


def _time(value: Any) -> Any:
    if not isinstance(value, int | float) or value <= 0:
        return None
    seconds = value / 1000 if value > 1e11 else value  # stores use both seconds and milliseconds
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=0).isoformat()


def _record(section: Section, row: sqlite3.Row | Mapping[str, Any], secrets: tuple[str, ...]) -> tuple[dict[str, Any], bool]:
    """One entry, and whether something in it was hidden."""
    record: dict[str, Any] = {}
    hidden = False
    for column in row.keys():
        value = row[column]
        if column in _TIMES:
            value = _time(value)
        elif column in _YES_NO:
            value = bool(value)
        elif column == "tags":
            value = [tag for tag in (value or "").split("\n") if tag]
        elif column == "windows":
            value = "; ".join(map(describe_window, json.loads(value)))
        elif section.key == "page_watches" and column == "schedule":
            value = json.loads(value)["label"] if value else None
        clean = [_clean(item, secrets) for item in value] if isinstance(value, list) else _clean(value, secrets)
        if isinstance(clean, str) and section.key != "packages" and contains_secret(clean):  # a tracking number can look like a card number
            clean = "\n".join(HIDDEN if contains_secret(line) else line for line in clean.split("\n"))
            clean = HIDDEN if contains_secret(clean) else clean
        hidden |= clean != value
        record[_NAMES.get(column, column)] = clean
    if section.key == "preferences" and _SECRET_LABEL.search(str(row["key"])):
        record["value"], hidden = HIDDEN, True
    return record, hidden


def _open_read_only(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def collect(
    data_dir: Path, *, chat_id: str, user_id: str, library: str, include_mac_check_settings: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Every section's entries for this person, and how many had something hidden. ``library`` is whose saved pages."""
    who = {"chat": chat_id, "user": user_id, "owner": library}
    secrets = _secret_values()
    paths = {"hearth": resolve_hearth_db_path(data_dir), "packages": Path(data_dir).expanduser() / "nb" / "package_watches.sqlite"}
    sections = tuple(section for section in SECTIONS if include_mac_check_settings or section.key not in _MAC_CHECK_SECTIONS)
    found: dict[str, list[dict[str, Any]]] = {section.key: [] for section in sections}
    masked = 0
    for name, path in paths.items():
        db = _open_read_only(path)
        if db is None:
            continue
        with closing(db):
            db.execute("BEGIN")  # one moment in time, even if something is saved meanwhile
            for section in (one for one in sections if one.database == name):
                there = {row["name"] for row in db.execute(f"PRAGMA table_info({section.table})")}
                if not there:
                    continue  # that feature was never used
                columns = ", ".join(f"{_WORKED_OUT[(section.table, column)]} AS {column}" if (section.table, column) in _WORKED_OUT else column
                                    for column in section.columns if column in there or (section.table, column) in _WORKED_OUT)
                where = f" WHERE {section.where}" if section.where else ""
                for row in db.execute(f"SELECT {columns} FROM {section.table}{where} ORDER BY {section.order}", who):
                    record, hidden = _record(section, row, secrets)
                    found[section.key].append(record)
                    masked += hidden
    return found, masked


# ---------------------------------------------------------------- writing


def _words(name: str) -> str:
    return name.replace("_", " ").capitalize()


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(value)
    return str(value)


def _markdown(section: Section, records: list[dict[str, Any]]) -> str:
    lines = [f"# {section.title}", ""]
    label, group = _NAMES.get(section.label, section.label), _NAMES.get(section.group, section.group)
    if group:
        current = None
        for record in records:
            if record[group] != current:
                current = record[group]
                lines += ([""] if lines[-1] else []) + [f"## {current}", ""]
            more = [f"{_words(name).lower()} {_shown(value)}" for name, value in record.items() if name not in (label, group, "created_at") and value]
            lines.append("- " + _shown(record[label]).replace("\n", "\n  ") + (f" ({', '.join(more)})" if more else ""))
        return "\n".join([*lines, ""])
    for number, record in enumerate(records, 1):
        head = _shown(record[label]).replace("\n", " ") if label and record.get(label) else f"{number}"
        lines += [f"## {head}", ""]
        rest = {name: _shown(value) for name, value in record.items() if name != label and value not in (None, "", []) and (name, value) != ("minutes_before", 0)}
        long = {name for name, value in rest.items() if name == "text" or "\n" in value}
        lines += [f"- {_words(name)}: {value}" for name, value in rest.items() if name not in long]
        for name in rest:
            if name in long:
                lines += ["", rest[name]]
        lines.append("")
    return "\n".join(lines)


def _readme(counts: dict[str, int], masked: int, made: str) -> str:
    rows = [f"- {section.title}: {counts[section.key]} (`readable/{section.key}.md`)" for section in SECTIONS if counts.get(section.key)]
    chat_exclusions = "- Your chat messages, and files or pictures you sent."
    if count := counts.get(_MAC_TRANSCRIPT.key):
        rows.append(f"- {_MAC_TRANSCRIPT.title}: {count} (`readable/mac_transcript.md`, `data/mac_transcript.json`)")
        chat_exclusions = "- Other chat messages, attachments, drafts, tool records and internal chat details."
    mac_checks = (
        "- Pending Mac check proposals, calendar identifiers, delivered check updates and run logs."
        if _MAC_CHECK_SECTIONS & counts.keys()
        else "- Settings for Hearth's checks of this Mac. Those are in `mac-checks.json`."
    )
    return "\n".join([
        "# Your Hearth data", "", f"Made on {made}, on your Mac. Nothing was sent anywhere.", "",
        "- `readable/` has pages you can open in any text app.", "- `data/` has the same entries as JSON, for other programs.",
        "- `manifest.json` lists what is here, with counts.", "", "## What's inside", "", *rows, "",
        "## What's not inside", "",
        "- Passwords, keys, tokens and card numbers." + (f" {masked} {'entry had' if masked == 1 else 'entries had'} something hidden for this reason." if masked else ""),
        chat_exclusions,
        "- Lists, reminders and other things that belong to a different Hearth chat.",
        "- Mail, calendar and contacts. Those stay in their own apps.",
        mac_checks,
        "- Spending and bill totals. Hearth works those out from your mail when you ask, and doesn't keep them.", "",
        "This file isn't encrypted. Anyone who can open it can read it.", "",
    ])


def build(found: dict[str, list[dict[str, Any]]], masked: int, now: datetime) -> bytes:
    """The ZIP, checked by reading it back."""
    made = now.replace(microsecond=0).isoformat()
    counts = {key: len(records) for key, records in found.items()}
    files = {"README.md": _readme(counts, masked, made)}
    for section in (*SECTIONS, _MAC_TRANSCRIPT):
        if records := found.get(section.key):
            files[f"data/{section.key}.json"] = json.dumps(records, ensure_ascii=False, indent=2) + "\n"
            files[f"readable/{section.key}.md"] = _markdown(section, records)
    files["manifest.json"] = json.dumps({
        "format": "hearth-export", "version": FORMAT_VERSION, "made_at": made, "total": sum(counts.values()), "counts": counts,
        "entries_with_hidden_values": masked, "files": sorted([*files, "manifest.json"]),
    }, indent=2) + "\n"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            entry = zipfile.ZipInfo(name, now.timetuple()[:6])
            entry.compress_type, entry.external_attr = zipfile.ZIP_DEFLATED, 0o600 << 16
            archive.writestr(entry, text)
    data = out.getvalue()
    _check(data, counts)
    return data


def _check(data: bytes, counts: dict[str, int]) -> None:
    secrets = _secret_values()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if archive.testzip() is not None:
            raise ValueError("damaged archive")
        for name in archive.namelist():
            text, key = archive.read(name).decode(), Path(name).stem
            if name.startswith("readable/") and any(secret in text for secret in secrets):
                raise ValueError("a secret was left in")
            if not name.startswith("data/"):
                continue
            records = json.loads(text)
            if len(records) != counts[key]:
                raise ValueError("wrong count")
            for value in (part for record in records for item in record.values() for part in (item if isinstance(item, list) else [item])):
                if _clean(value, secrets) != value or (isinstance(value, str) and key != "packages" and contains_secret(value)):
                    raise ValueError("a secret was left in")


def save_export_to_folder(
    data_dir: Path, *, chat_id: str, user_id: str, library: str, destination: Path | None = None,
    include_mac_check_settings: bool = False,
    selected_mac_transcript: Sequence[Mapping[str, object]] | None = None,
) -> Path | None:
    """Save a private export in an existing chosen folder, or return None on cancellation.

    To opt in to chat text, pass the saved messages from the single Mac chat the user
    selected, in transcript order, as rows with `role` and `content` fields.
    """
    if destination is None:
        return None
    if not stat.S_ISDIR(destination.stat().st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), destination)

    found, masked = collect(
        data_dir, chat_id=chat_id, user_id=user_id, library=library, include_mac_check_settings=include_mac_check_settings,
    )
    if selected_mac_transcript is not None:
        secrets = _secret_values()
        messages = found[_MAC_TRANSCRIPT.key] = []
        for row in selected_mac_transcript:
            role, text = row.get("role"), row.get("content")
            if role in ("user", "assistant") and isinstance(text, str) and text.strip():
                record, hidden = _record(_MAC_TRANSCRIPT, {"role": role, "text": text}, secrets)
                messages.append(record)
                masked += hidden
    now = datetime.now().astimezone()
    return _write_new(destination, f"hearth-export-{now:%Y-%m-%d}.zip", build(found, masked, now))


# ---------------------------------------------------------------- the turn and the yes


async def handle_turn(ctx: TurnContext) -> str | None:
    wanted = operation(ctx.user_text)
    if wanted is None:
        return None
    if wanted == "how":
        return HOW_REPLY
    chat_id, user_id = str(ctx.chat_id), str(ctx.user_id)
    if ctx.trace_channel == "telegram" and chat_id != user_id:
        return PRIVATE_CHAT  # a group chat: other people would see the question, and the lists are shared
    library = library_owner(ctx)
    try:
        found, _masked = await asyncio.wait_for(
            asyncio.to_thread(collect, Path(ctx.settings.data_dir), chat_id=chat_id, user_id=user_id, library=library), _TIMEOUT_S)
    except (sqlite3.Error, OSError, TimeoutError):
        return "I couldn't read your saved data just now. Nothing was exported."
    counts = {key: len(records) for key, records in found.items() if records}
    if not counts:
        return EMPTY

    from hearth_nb.channels.telegram_approvals import approval_gate_for

    ctx.approval_gate = gate = ctx.approval_gate or approval_gate_for(ctx.settings)
    register_export_all_executor(gate, Path(ctx.settings.data_dir))
    return gate.request(chat_id, action_type=DATA_EXPORT_ACTION, impact=ImpactTag.OUTBOUND, summary="", user_id=ctx.user_id,
                        payload={"counts": counts, "user_id": user_id, "library": library})


def approval_summary(payload: dict[str, Any]) -> str:
    counts = payload["counts"]
    lines = ["Save a ZIP of your Hearth data in Hearth's files folder on this Mac:"]
    lines += [f"- {section.title}: {counts[section.key]}" for section in SECTIONS if counts.get(section.key)]
    lines += [
        "Passwords, keys, tokens and card numbers are left out. So are your chat messages and the files you sent.",
        "The ZIP isn't encrypted, so anyone who can open it can read it. I won't send it anywhere.",
    ]
    return "\n".join(lines)


def _save(data_dir: Path, chat_id: str, user_id: str, library: str) -> tuple[Path, int, int]:
    found, masked = collect(data_dir, chat_id=chat_id, user_id=user_id, library=library)
    now = datetime.now().astimezone()
    data = build(found, masked, now)
    folder = data_dir / "files" / safe_file_key(chat_id)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return _write_new(folder, f"hearth-export-{now:%Y-%m-%d}.zip", data), sum(map(len, found.values())), masked


def register_export_all_executor(gate: ApprovalGate, data_dir: Path) -> None:
    from hearth_nb.tools.gated import run_async_approval

    async def execute(payload: dict[str, Any]) -> str:
        if not enabled() or scheduled_run_active():
            return "Exporting is turned off. I didn't save anything."
        try:
            path, total, masked = await asyncio.to_thread(
                _save, Path(data_dir), str(payload["_hearth_chat_id"]), str(payload["user_id"]), str(payload["library"]))
        except (sqlite3.Error, OSError, ValueError):
            return "I couldn't make the export. Nothing was saved."
        hidden = f" I hid passwords or keys in {masked} of them." if masked else ""
        return f"Saved {total} {'entry' if total == 1 else 'entries'} in {path}.{hidden} Open README.md first."

    gate.register_executor(DATA_EXPORT_ACTION, lambda payload: run_async_approval(execute(payload)))

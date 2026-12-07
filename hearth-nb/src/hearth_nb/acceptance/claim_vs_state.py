"""HEA-187: claim-versus-state oracle for mutating verbs (acceptance + Mac runs).

Snapshots ``hearth.db`` and ``reminders.db`` with stdlib ``sqlite3`` (public domain
SQLite). Considered MIT options ``deepdiff`` and ``dictdiffer`` for row diffs; skipped
because table snapshots are small and a bespoke diff keeps the dependency graph unchanged.

Send claims are matched to successful ``send_outbound_message`` / ``send_email`` tool
spans on the same turn (``traces.db``), not a row in ``hearth.db``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from hearth_nb.action_verify import (
    reply_claims_delete_action,
    reply_claims_reminder_complete,
    reply_claims_reminder_set,
    reply_claims_reminder_update,
    reply_claims_save,
    reply_claims_send,
)
from hearth_nb.document_memory import resolve_hearth_db_path

_SEND_TOOLS = frozenset({"send_outbound_message", "send_email"})
_SEND_SUCCESS = re.compile(
    r"(?:success|(?:sent|(?:message|email) (?:was )?sent|sent (?:the )?(?:message|email))"
    r"(?: successfully)?)[.!]?",
    re.IGNORECASE,
)

_FORGET_CLAIM = re.compile(
    r"\b(?:i['’]?ve\s+forgotten|i\s+have\s+forgotten|forgot\s+(?:that|your|the)|"
    r"removed\s+from\s+(?:memory|your\s+list)|removed(?=\s+.+\s+from\s+memory)|"
    r"deleted\s+(?:that|your|the)\s+preference)\b",
    re.IGNORECASE,
)
_SAVE_ACTION = re.compile(
    r"\b(?:saved(?:\s+your)?\s+preference|i['’]?ll remember|i will remember|"
    r"i['’]?ve saved|i have saved|preference was saved|saved that)\b",
    re.IGNORECASE,
)
_REMINDER_ACTIONS = {
    verb: re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE)
    for verb, pattern in {
        "set": (
            r"reminder (?:is |was )?set|(?:set|created|added) (?:a |the |your )?reminder|"
            r"i['’]?ll remind you"
        ),
        "cancel": (
            r"reminder (?:(?:is|was|has been) )?cancell?ed|"
            r"(?:cancell?ed|removed|deleted)(?: (?:the |that |your )?reminder)?"
        ),
        "update": r"reminder (?:is |was )?updated|updated (?:the |that |your )?reminder",
        "complete": (
            r"reminder (?:is |was )?completed?|completed (?:the |that |your )?reminder|"
            r"marked (?:the |that |your )?reminder (?:as )?complete"
        ),
    }.items()
}
_CLAUSE_BREAK = re.compile(r"[.!?;](?=\s|$)|\n")
_GENERIC_TARGETS = frozenset({"", "it", "that", "this", "preference", "reminder", "memory"})
_LEADING_TARGET_WORDS = re.compile(r"^(?:(?:that|this|the|your|a|about|to)\s+)+", re.IGNORECASE)
_REMINDER_TIME = re.compile(
    r"(?:today|tomorrow|tonight|(?:next )?(?:monday|tuesday|wednesday|thursday|friday|"
    r"saturday|sunday))(?:\s+at\s+.+)?|(?:at\s+)?\d[\d:./+ -]*(?:\s*[ap]m)?",
    re.IGNORECASE,
)

_NEG_PREFIX = re.compile(
    r"(?:not|never|cannot|can't|didn't|did not|wasn't|was not|without|no)\W*$",
    re.IGNORECASE,
)
_NOTE_SAVE_CLAIM = re.compile(r"\bsaved (?:that )?note\b", re.IGNORECASE)


@dataclass(frozen=True)
class HearthStateSnapshot:
    preferences: tuple[dict[str, Any], ...]
    thread_documents: tuple[dict[str, Any], ...]
    notes: tuple[dict[str, Any], ...]
    reminders: tuple[dict[str, Any], ...]
    successful_send_tools: frozenset[str]


def _claim_match(text: str, pattern: re.Pattern[str]) -> re.Match[str] | None:
    for match in pattern.finditer(text or ""):
        window = text[max(0, match.start() - 32) : match.start()]
        if _NEG_PREFIX.search(window):
            continue
        return match
    return None


def reply_claims_forget(reply: str) -> bool:
    return _claim_match(reply, _FORGET_CLAIM) is not None


def reply_claims_set(reply: str) -> bool:
    return (
        reply_claims_reminder_set(reply)
        or _claim_match(reply, _REMINDER_ACTIONS["set"]) is not None
    )


def reply_claims_cancel(reply: str) -> bool:
    return reply_claims_delete_action(reply)


MUTATING_VERBS = (
    "save",
    "set",
    "cancel",
    "update",
    "complete",
    "forget",
    "send",
)


def _claims_in_clause(reply: str) -> set[str]:
    claims: set[str] = set()
    if reply_claims_save(reply):
        claims.add("save")
    if reply_claims_set(reply):
        claims.add("set")
    forget = reply_claims_forget(reply)
    if reply_claims_cancel(reply) and not forget:
        claims.add("cancel")
    if reply_claims_reminder_update(reply):
        claims.add("update")
    if reply_claims_reminder_complete(reply):
        claims.add("complete")
    if forget:
        claims.add("forget")
    if reply_claims_send(reply):
        claims.add("send")
    return claims


def mutating_claims_in_reply(reply: str) -> frozenset[str]:
    return frozenset(
        verb for clause in _CLAUSE_BREAK.split(reply) for verb in _claims_in_clause(clause)
    )


def _table_rows(path: Path, table: str) -> tuple[dict[str, Any], ...]:
    if not path.is_file():
        return ()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        return tuple(dict(row) for row in rows)
    except sqlite3.OperationalError:
        return ()
    finally:
        conn.close()


def _reminders_path(data_dir: Path) -> Path:
    return Path(data_dir) / "nb" / "reminders.db"


def snapshot_hearth_state(
    data_dir: Path,
    *,
    successful_send_tools: Sequence[str] = (),
) -> HearthStateSnapshot:
    hearth = resolve_hearth_db_path(data_dir)
    return HearthStateSnapshot(
        preferences=_table_rows(hearth, "preferences"),
        thread_documents=_table_rows(hearth, "thread_documents"),
        notes=_table_rows(hearth, "notes"),
        reminders=_table_rows(_reminders_path(data_dir), "reminders"),
        successful_send_tools=frozenset(
            name for name in successful_send_tools if name in _SEND_TOOLS
        ),
    )


@dataclass(frozen=True)
class StateDiff:
    preferences_added: frozenset[str]
    preferences_changed: frozenset[str]
    preferences_removed: frozenset[str]
    notes_added: frozenset[str]
    reminders_added: frozenset[str]
    reminders_canceled: frozenset[str]
    reminders_completed: frozenset[str]
    reminders_updated: frozenset[str]
    send_tools_ok: frozenset[str]


def _pref_map(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row["key"]): row for row in rows if row.get("key") is not None}


def _rem_map(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row["id"]): row for row in rows if row.get("id") is not None}


def _note_map(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row["id"]): row for row in rows if row.get("id") is not None}


def diff_hearth_state(before: HearthStateSnapshot, after: HearthStateSnapshot) -> StateDiff:
    b_pref, a_pref = _pref_map(before.preferences), _pref_map(after.preferences)
    added_p = frozenset(k for k in a_pref if k not in b_pref)
    removed_p = frozenset(k for k in b_pref if k not in a_pref)
    changed_p = frozenset(
        k
        for k in b_pref.keys() & a_pref.keys()
        if b_pref[k].get("value") != a_pref[k].get("value")
    )

    b_notes, a_notes = _note_map(before.notes), _note_map(after.notes)
    added_notes = frozenset(k for k in a_notes if k not in b_notes)

    b_rem, a_rem = _rem_map(before.reminders), _rem_map(after.reminders)
    added_r = frozenset(k for k in a_rem if k not in b_rem)
    canceled: set[str] = set()
    completed: set[str] = set()
    updated: set[str] = set()
    for rid, row in a_rem.items():
        prev = b_rem.get(rid)
        if prev is None:
            continue
        status_before = str(prev.get("status") or "")
        status_after = str(row.get("status") or "")
        if status_before != status_after:
            if status_after == "canceled":
                canceled.add(rid)
            elif status_after == "completed":
                completed.add(rid)
        if status_after == "pending" and (
            prev.get("text") != row.get("text") or prev.get("due_at_utc") != row.get("due_at_utc")
        ):
            updated.add(rid)

    send_ok = after.successful_send_tools
    return StateDiff(
        preferences_added=added_p,
        preferences_changed=changed_p,
        preferences_removed=removed_p,
        notes_added=added_notes,
        reminders_added=added_r,
        reminders_canceled=frozenset(canceled),
        reminders_completed=frozenset(completed),
        reminders_updated=frozenset(updated),
        send_tools_ok=send_ok,
    )


def _normalized_target(value: Any) -> str:
    text = " ".join(str(value or "").strip(" \t\"'`“”‘’*#").casefold().split())
    return text.rstrip(".!?")


def _preference_backs_claim(claim: str, reply: str, row: dict[str, Any]) -> bool:
    action = _claim_match(reply, _SAVE_ACTION if claim == "save" else _FORGET_CLAIM)
    if action is None:
        return False
    target = _LEADING_TARGET_WORDS.sub("", reply[action.end() :].lstrip(" :"))
    target = re.sub(r"^(?:preference\s*:\s*|you prefer\s+)", "", target, flags=re.IGNORECASE)
    target = re.sub(r"\s+from (?:memory|your list)$", "", target, flags=re.IGNORECASE)
    key = _normalized_target(row["key"]).replace("_", " ")
    value = _normalized_target(row.get("value"))
    assignment = re.fullmatch(r"(.+?)(?:\s+is\s+|\s*=\s*)(.+)", target, re.IGNORECASE)
    if assignment:
        named_key, named_value = assignment.groups()
        return (
            _normalized_target(named_key).replace("_", " ") == key
            and _normalized_target(named_value) == value
        )
    target = _normalized_target(target)
    return target not in _GENERIC_TARGETS and (
        target.replace("_", " ") == key or (claim == "save" and target == value)
    )


def _reminder_target(claim: str, reply: str) -> str:
    action = _claim_match(reply, _REMINDER_ACTIONS[claim])
    if action is None:
        return ""
    target = reply[action.end() :].strip()
    if target.startswith(":"):
        target = target[1:].strip()
    elif target.casefold().startswith("for "):
        # The tool's dated confirmation names the title after a colon.
        when, colon, title = target[4:].partition(": ")
        if not colon and _REMINDER_TIME.fullmatch(when):
            return ""
        target = title if colon else _LEADING_TARGET_WORDS.sub("", when)
    else:
        if not target:
            target = re.sub(
                r"^reminder\s+|\s+(?:is|was|has been)$",
                "",
                reply[: action.start()].strip(),
                flags=re.IGNORECASE,
            )
        target = _LEADING_TARGET_WORDS.sub("", target)
        target = re.sub(r"\s+reminder$", "", target, flags=re.IGNORECASE)
    target = re.sub(r"^id\s*[=: ]\s*", "", target, flags=re.IGNORECASE)
    return _normalized_target(target)


def _diff_backs_claim(
    claim: str,
    reply: str,
    diff: StateDiff,
    before: HearthStateSnapshot,
    after: HearthStateSnapshot,
) -> bool:
    if claim == "send":
        return bool(diff.send_tools_ok)
    if claim in {"save", "forget"}:
        if claim == "save":
            if diff.notes_added and _NOTE_SAVE_CLAIM.search(reply):
                return True
            b_map = _pref_map(before.preferences)
            for row in after.preferences:
                if not _preference_backs_claim(claim, reply, row):
                    continue
                key = str(row["key"])
                if key in diff.preferences_added | diff.preferences_changed:
                    return True
                prev = b_map.get(key)
                if prev is not None and prev.get("value") == row.get("value"):
                    return True
            return False
        else:
            # Overwriting a preference with another value is a save. Clearing it is a removal.
            cleared = {str(row["key"]) for row in after.preferences if not row.get("value")}
            keys = diff.preferences_removed | (diff.preferences_changed & cleared)
            return any(
                _preference_backs_claim(claim, reply, row)
                for row in before.preferences
                if str(row["key"]) in keys
            )

    ids = {
        "set": diff.reminders_added,
        "cancel": diff.reminders_canceled,
        "update": diff.reminders_updated,
        "complete": diff.reminders_completed,
    }[claim]
    target = _reminder_target(claim, reply)
    # An update can identify the reminder by its previous title or its new title.
    rows = before.reminders + after.reminders if claim == "update" else after.reminders
    return target not in _GENERIC_TARGETS and any(
        target in {_normalized_target(row["id"]), _normalized_target(row.get("text"))}
        for row in rows
        if str(row["id"]) in ids
    )


def unbacked_mutating_claims(
    reply: str,
    before: HearthStateSnapshot,
    after: HearthStateSnapshot,
) -> list[str]:
    diff = diff_hearth_state(before, after)
    unbacked = {
        verb
        for clause in _CLAUSE_BREAK.split(reply)
        for verb in _claims_in_clause(clause)
        if not _diff_backs_claim(verb, clause, diff, before, after)
    }
    return sorted(unbacked)


def assert_claim_vs_state(
    reply: str,
    before: HearthStateSnapshot,
    after: HearthStateSnapshot,
) -> None:
    """Fail when the reply claims a mutating success with no matching store change."""
    bad = unbacked_mutating_claims(reply, before, after)
    if bad:
        raise AssertionError(
            f"claim-vs-state: reply claims {bad} with no matching state change or send result: {reply!r}"
        )


def successful_send_tools_from_trace(data_dir: Path) -> frozenset[str]:
    """Require both an OK tool span and an explicit send receipt on the latest turn."""
    path = Path(data_dir) / "nb" / "traces.db"
    if not path.is_file():
        return frozenset()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        turn = conn.execute(
            "SELECT trace_id FROM turns ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        if turn is None:
            return frozenset()
        trace_id = str(turn["trace_id"])
        rows = conn.execute(
            "SELECT status, attrs FROM spans WHERE trace_id=? AND kind='tool'",
            (trace_id,),
        ).fetchall()
    finally:
        conn.close()
    ok: set[str] = set()
    for row in rows:
        if row["status"] != "ok":
            continue
        try:
            attrs = json.loads(row["attrs"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(attrs, dict):
            continue
        tool = attrs.get("tool")
        result = attrs.get("result")
        if (
            isinstance(tool, str)
            and tool in _SEND_TOOLS
            and isinstance(result, str)
            and _SEND_SUCCESS.fullmatch(result.strip())
        ):
            ok.add(tool)
    return frozenset(ok)

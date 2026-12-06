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

_FORGET_CLAIM = re.compile(
    r"\b(?:i['’]?ve\s+forgotten|i\s+have\s+forgotten|forgot\s+(?:that|your|the)|"
    r"removed\s+from\s+(?:memory|your\s+list)|deleted\s+(?:that|your)\s+preference)\b",
    re.IGNORECASE,
)

_NEG_PREFIX = re.compile(
    r"(?:not|never|cannot|can't|didn't|did not|wasn't|was not|without|no)\W*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HearthStateSnapshot:
    preferences: tuple[dict[str, Any], ...]
    thread_documents: tuple[dict[str, Any], ...]
    reminders: tuple[dict[str, Any], ...]
    successful_send_tools: frozenset[str]


def _claim_present(text: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(text or ""):
        window = text[max(0, match.start() - 32) : match.start()]
        if _NEG_PREFIX.search(window):
            continue
        return True
    return False


def reply_claims_forget(reply: str) -> bool:
    return _claim_present(reply, _FORGET_CLAIM)


def reply_claims_set(reply: str) -> bool:
    return reply_claims_reminder_set(reply)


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


def mutating_claims_in_reply(reply: str) -> frozenset[str]:
    claims: set[str] = set()
    if reply_claims_save(reply):
        claims.add("save")
    if reply_claims_set(reply):
        claims.add("set")
    if reply_claims_cancel(reply):
        claims.add("cancel")
    if reply_claims_reminder_update(reply):
        claims.add("update")
    if reply_claims_reminder_complete(reply):
        claims.add("complete")
    if reply_claims_forget(reply):
        claims.add("forget")
    if reply_claims_send(reply):
        claims.add("send")
    return frozenset(claims)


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
    reminders_added: frozenset[str]
    reminders_canceled: frozenset[str]
    reminders_completed: frozenset[str]
    reminders_updated: frozenset[str]
    send_tools_ok: frozenset[str]


def _pref_map(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row["key"]): row for row in rows if row.get("key") is not None}


def _rem_map(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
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
        reminders_added=added_r,
        reminders_canceled=canceled,
        reminders_completed=completed,
        reminders_updated=frozenset(updated),
        send_tools_ok=send_ok,
    )


def _diff_backs_claim(claim: str, diff: StateDiff) -> bool:
    if claim == "save":
        return bool(diff.preferences_added or diff.preferences_changed)
    if claim == "set":
        return bool(diff.reminders_added)
    if claim == "cancel":
        return bool(diff.reminders_canceled)
    if claim == "update":
        return bool(diff.reminders_updated)
    if claim == "complete":
        return bool(diff.reminders_completed)
    if claim == "forget":
        return bool(diff.preferences_removed or diff.reminders_canceled)
    if claim == "send":
        return bool(diff.send_tools_ok)
    return False


def unbacked_mutating_claims(
    reply: str,
    before: HearthStateSnapshot,
    after: HearthStateSnapshot,
) -> list[str]:
    claims = mutating_claims_in_reply(reply)
    if not claims:
        return []
    diff = diff_hearth_state(before, after)
    return sorted(verb for verb in claims if not _diff_backs_claim(verb, diff))


def assert_claim_vs_state(
    reply: str,
    before: HearthStateSnapshot,
    after: HearthStateSnapshot,
) -> None:
    """Fail when the reply claims a mutating success with no matching store change."""
    bad = unbacked_mutating_claims(reply, before, after)
    if bad:
        raise AssertionError(
            f"claim-vs-state: reply claims {bad} with no matching row change: {reply!r}"
        )


def successful_send_tools_from_trace(data_dir: Path) -> frozenset[str]:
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
            "SELECT attrs FROM spans WHERE trace_id=? AND kind='tool'",
            (trace_id,),
        ).fetchall()
    finally:
        conn.close()
    ok: set[str] = set()
    for row in rows:
        try:
            attrs = json.loads(row["attrs"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            attrs = {}
        tool = str(attrs.get("tool") or "")
        if tool not in _SEND_TOOLS:
            continue
        result = str(attrs.get("result") or "").lower()
        if "tool_error" in result or "approval_required" in result:
            continue
        if "denied" in result or "didn't send" in result:
            continue
        ok.add(tool)
    return frozenset(ok)
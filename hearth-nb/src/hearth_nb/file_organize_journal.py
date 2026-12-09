"""Durable organize journal in hearth.db — inverse logged before each mutation (HEA-91)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from hearth_nb.store.db import get_hearth_db, lookup_hearth_handle, resolve_hearth_db_path

_LOCK = threading.RLock()
_EXECUTING = "__executing__"
_PARTIAL = "__partial__:"
_EXECUTING_STALE_SECONDS = 120


def bound_plan_hash(steps: list[dict[str, Any]]) -> str:
    import hashlib

    raw = json.dumps(steps, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class OrganizeClaim(str, Enum):
    OK = "ok"
    DUPLICATE = "duplicate"
    IN_FLIGHT = "in_flight"
    PLAN_MISMATCH = "plan_mismatch"


def _conn() -> sqlite3.Connection:
    data = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    path = resolve_hearth_db_path(data)
    shared = lookup_hearth_handle(path)
    if shared is not None:
        return shared.conn
    return get_hearth_db(data).conn


def reset_file_organize_journal_for_tests() -> None:
    with _LOCK:
        _conn().execute("DELETE FROM file_organize_by_approval")
        _conn().commit()


def begin_claim(approval_id: str, *, plan_hash: str) -> tuple[OrganizeClaim, str | None, list[dict[str, Any]]]:
    aid = str(approval_id or "").strip()
    if not aid:
        return OrganizeClaim.OK, None, []
    want = str(plan_hash or "").strip()
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        c = _conn()
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT plan_hash, outcome_message, inverse_json, written_at "
            "FROM file_organize_by_approval WHERE approval_id=?",
            (aid,),
        ).fetchone()
        if row is None:
            c.execute(
                "INSERT INTO file_organize_by_approval VALUES (?,?,?,?,?)",
                (aid, want, _EXECUTING, "[]", stamp),
            )
            c.commit()
            return OrganizeClaim.OK, None, []
        stored_hash, outcome, inv_raw, written_at = (
            str(row[0]),
            str(row[1]),
            str(row[2]),
            str(row[3]) if row[3] is not None else "",
        )
        inv = json.loads(inv_raw or "[]")
        if want and stored_hash and want != stored_hash:
            c.commit()
            return OrganizeClaim.PLAN_MISMATCH, outcome or None, inv
        if outcome and outcome not in {_EXECUTING} and not outcome.startswith(_PARTIAL):
            c.commit()
            return OrganizeClaim.DUPLICATE, outcome, inv
        if outcome.startswith(_PARTIAL):
            c.commit()
            return OrganizeClaim.OK, None, inv
        if inv and outcome == _EXECUTING:
            c.commit()
            return OrganizeClaim.OK, None, inv
        if outcome == _EXECUTING:
            if not inv and written_at:
                try:
                    started = datetime.fromisoformat(written_at.replace("Z", "+00:00"))
                    age = (datetime.now(UTC) - started).total_seconds()
                except ValueError:
                    age = 0.0
                if age >= _EXECUTING_STALE_SECONDS:
                    c.execute(
                        "UPDATE file_organize_by_approval SET written_at=? WHERE approval_id=?",
                        (stamp, aid),
                    )
                    c.commit()
                    return OrganizeClaim.OK, None, []
            c.commit()
            return OrganizeClaim.IN_FLIGHT, None, inv
        c.commit()
        return OrganizeClaim.IN_FLIGHT, None, inv


def journal_inverse_before_mutation(
    approval_id: str,
    *,
    inverse_step: dict[str, Any],
    partial_label: str,
) -> list[dict[str, Any]]:
    """Append inverse to sqlite and commit before touching the filesystem."""
    aid = str(approval_id or "").strip()
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    with _LOCK:
        c = _conn()
        row = c.execute(
            "SELECT inverse_json FROM file_organize_by_approval WHERE approval_id=?",
            (aid,),
        ).fetchone()
        steps = json.loads(str(row[0] or "[]")) if row else []
        steps.append(inverse_step)
        inv = json.dumps(steps, ensure_ascii=False)
        c.execute(
            "UPDATE file_organize_by_approval SET inverse_json=?, outcome_message=?, written_at=? WHERE approval_id=?",
            (inv, f"{_PARTIAL}{partial_label}", stamp, aid),
        )
        c.commit()
    return steps


def rollback_last_journal_step(approval_id: str) -> list[dict[str, Any]]:
    """Drop the last inverse step when a journaled mutation did not run."""
    aid = str(approval_id or "").strip()
    with _LOCK:
        c = _conn()
        row = c.execute(
            "SELECT inverse_json FROM file_organize_by_approval WHERE approval_id=?",
            (aid,),
        ).fetchone()
        steps = json.loads(str(row[0] or "[]")) if row else []
        if steps:
            steps = steps[:-1]
        inv = json.dumps(steps, ensure_ascii=False)
        c.execute(
            "UPDATE file_organize_by_approval SET inverse_json=? WHERE approval_id=?",
            (inv, aid),
        )
        c.commit()
    return steps


def load_inverse(approval_id: str) -> list[dict[str, Any]]:
    with _LOCK:
        row = _conn().execute(
            "SELECT inverse_json FROM file_organize_by_approval WHERE approval_id=?",
            (str(approval_id),),
        ).fetchone()
    return json.loads(str(row[0] or "[]")) if row else []


def finish_claim(
    approval_id: str,
    *,
    plan_hash: str,
    outcome: str,
    inverse_steps: list[dict[str, Any]],
) -> None:
    aid = str(approval_id or "").strip()
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    inv = json.dumps(inverse_steps, ensure_ascii=False)
    with _LOCK:
        c = _conn()
        c.execute(
            "INSERT INTO file_organize_by_approval VALUES (?,?,?,?,?) "
            "ON CONFLICT(approval_id) DO UPDATE SET plan_hash=excluded.plan_hash, "
            "outcome_message=excluded.outcome_message, inverse_json=excluded.inverse_json, "
            "written_at=excluded.written_at",
            (aid, plan_hash, outcome, inv, stamp),
        )
        c.commit()


def abandon_empty_claim(approval_id: str) -> None:
    aid = str(approval_id or "").strip()
    with _LOCK:
        c = _conn()
        c.execute(
            "DELETE FROM file_organize_by_approval WHERE approval_id=? AND outcome_message=? AND inverse_json='[]'",
            (aid, _EXECUTING),
        )
        c.commit()
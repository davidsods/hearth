"""Durable approval claims and inverse steps for HEA-91."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from hearth_nb.store.db import get_hearth_db

_EXECUTING = "__executing__"


def bound_plan_hash(steps: list[dict[str, Any]]) -> str:
    raw = json.dumps(steps, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class OrganizeClaim(str, Enum):
    OK = "ok"
    DUPLICATE = "duplicate"
    IN_FLIGHT = "in_flight"
    PLAN_MISMATCH = "plan_mismatch"


def _handle():
    return get_hearth_db(Path(os.environ.get("HEARTH_DATA_DIR", "data")))


@contextmanager
def _transaction():
    handle = _handle()
    with handle.lock, handle.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _stamp() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def begin_claim(
    approval_id: str, *, plan_hash: str
) -> tuple[OrganizeClaim, str | None, list[dict[str, Any]]]:
    """Return the owner ID on success or the stored outcome for a duplicate."""
    aid, digest = approval_id.strip(), plan_hash.strip()
    if not aid or not digest:
        raise ValueError("An approval ID and plan hash are required.")
    with _transaction() as conn:
        row = conn.execute(
            "SELECT plan_hash, outcome_message, inverse_json "
            "FROM file_organize_by_approval WHERE approval_id=?", (aid,),
        ).fetchone()
        if row is None:
            owner = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO file_organize_by_approval VALUES (?,?,?,?,?)",
                (aid, digest, _EXECUTING + owner, "[]", _stamp()),
            )
            return OrganizeClaim.OK, owner, []
        stored_hash, outcome, raw = row
        steps = json.loads(raw)
        if stored_hash != digest:
            return OrganizeClaim.PLAN_MISMATCH, None, steps
        if outcome.startswith((_EXECUTING, "__partial__:")):
            return OrganizeClaim.IN_FLIGHT, None, steps
        return OrganizeClaim.DUPLICATE, outcome, steps


def journal_inverse_before_mutation(
    approval_id: str, *, owner: str, inverse_step: dict[str, Any]
) -> list[dict[str, Any]]:
    """Commit an inverse for the current owner before any filesystem mutation."""
    if not approval_id.strip() or not owner:
        raise ValueError("An owned approval is required.")
    binding = (approval_id.strip(), _EXECUTING + owner)
    with _transaction() as conn:
        row = conn.execute(
            "SELECT inverse_json FROM file_organize_by_approval "
            "WHERE approval_id=? AND outcome_message=?", binding,
        ).fetchone()
        if row is None:
            raise ValueError("An owned approval is required.")
        steps = json.loads(row[0])
        steps.append(inverse_step)
        updated = conn.execute(
            "UPDATE file_organize_by_approval SET inverse_json=?, written_at=? "
            "WHERE approval_id=? AND outcome_message=?",
            (json.dumps(steps, ensure_ascii=False), _stamp(), *binding),
        )
        if updated.rowcount != 1:
            raise ValueError("The inverse was not stored.")
        return steps

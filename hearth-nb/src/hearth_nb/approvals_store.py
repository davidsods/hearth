"""SQLite-backed approval rows (HEA-239). Single ``connect`` for HEA-243 cutover."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal

_LEGACY_TABLE = "pending_approvals"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    EXECUTED = "executed"


ClaimKind = Literal["ok", "forged", "expired", "gone", "replay", "in_flight"]

_STUCK_APPROVED_OUTCOME = (
    "That approval was interrupted before it finished. I did not run the action."
)
_DB_FILE_MODE = 0o600
_DB_DIR_MODE = 0o700


def default_approval_ttl_seconds() -> int:
    raw = os.environ.get("HEARTH_NB_APPROVAL_TTL_SECONDS", "").strip()
    if raw.isdigit():
        return max(60, int(raw))
    return 24 * 3600


def approvals_db_path(data_dir: Path) -> Path:
    return Path(data_dir) / "nb" / "approvals.db"


def _chmod_db_family(path: Path) -> None:
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            os.chmod(candidate, _DB_FILE_MODE)


def _prepare_db_path(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, _DB_DIR_MODE)
    if path.exists():
        _chmod_db_family(path)


def connect(
    data_dir: Path | None = None,
    *,
    db_path: Path | str | None = None,
) -> sqlite3.Connection:
    """Open the approvals database and ensure schema (stdlib sqlite3 only)."""
    if db_path is None:
        if data_dir is None:
            raise ValueError("connect requires data_dir or db_path")
        path = approvals_db_path(data_dir)
    else:
        path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
    if str(path) != ":memory:":
        _prepare_db_path(path)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn)
    if str(path) != ":memory:":
        _chmod_db_family(path)
    return conn


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS approvals ("
        "id TEXT PRIMARY KEY, "
        "tool TEXT NOT NULL, "
        "args_json TEXT NOT NULL, "
        "description TEXT NOT NULL, "
        "impact TEXT NOT NULL, "
        "created_at TEXT NOT NULL, "
        "expires_at TEXT NOT NULL, "
        "chat_id TEXT NOT NULL, "
        "user_id TEXT NOT NULL, "
        "status TEXT NOT NULL, "
        "outcome_message TEXT, "
        "extra_json TEXT)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approvals_chat_user_status "
        "ON approvals(chat_id, user_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approvals_chat_status "
        "ON approvals(chat_id, status)"
    )
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_LEGACY_TABLE} ("
        "chat_id TEXT PRIMARY KEY, "
        "action_type TEXT NOT NULL, "
        "payload_json TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    conn.commit()
    _migrate_legacy_pending(conn)
    _recover_stuck_approved_rows(conn)


def _recover_stuck_approved_rows(conn: sqlite3.Connection) -> None:
    """Rows left in ``approved`` after a crash must not auto-execute again."""
    conn.execute(
        "UPDATE approvals SET status=?, outcome_message=? WHERE status=?",
        (
            ApprovalStatus.EXPIRED.value,
            _STUCK_APPROVED_OUTCOME,
            ApprovalStatus.APPROVED.value,
        ),
    )
    conn.commit()


def _legacy_payload(
    *,
    tool: str,
    args: dict[str, Any],
    description: str,
    impact: str,
    approval_id: str,
    extra: dict[str, Any],
) -> dict[str, Any]:
    body = dict(args)
    body["impact"] = impact
    body["summary"] = description
    body["action_id"] = approval_id
    body.update(extra)
    return body


def _migrate_legacy_pending(conn: sqlite3.Connection) -> None:
    try:
        row = conn.execute(
            f"SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
            ,
            (_LEGACY_TABLE,),
        ).fetchone()
    except sqlite3.Error:
        return
    if row is None:
        return
    pending = conn.execute(
        f"SELECT chat_id, action_type, payload_json, created_at FROM {_LEGACY_TABLE}"
    ).fetchall()
    if not pending:
        return
    have = conn.execute("SELECT 1 FROM approvals LIMIT 1").fetchone()
    if have is not None:
        return
    now = _utc_now()
    ttl = default_approval_ttl_seconds()
    for legacy in pending:
        try:
            payload = json.loads(str(legacy["payload_json"]))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        tool = str(legacy["action_type"])
        summary = str(payload.get("summary") or tool)
        impact = str(payload.get("impact") or "outbound")
        args = {
            k: v
            for k, v in payload.items()
            if k
            not in {
                "impact",
                "summary",
                "action_id",
                "supersedes_action_id",
                "confirm_shown",
                "confirm_prompt",
                "_hearth_shortcut_approved",
            }
        }
        extra = {
            k: payload[k]
            for k in (
                "action_id",
                "supersedes_action_id",
                "confirm_shown",
                "confirm_prompt",
            )
            if k in payload
        }
        approval_id = str(extra.get("action_id") or secrets.token_urlsafe(24))
        created = str(legacy["created_at"] or _iso(now))
        try:
            created_dt = _parse_iso(created)
        except ValueError:
            created_dt = now
        expires = _iso(created_dt + timedelta(seconds=ttl))
        conn.execute(
            "INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                approval_id,
                tool,
                json.dumps(args, sort_keys=True),
                summary,
                impact,
                _iso(created_dt),
                expires,
                str(legacy["chat_id"]),
                str(legacy["chat_id"]),
                ApprovalStatus.PENDING.value,
                None,
                json.dumps(extra) if extra else None,
            ),
        )
    conn.commit()


@dataclass(frozen=True)
class ApprovalRow:
    id: str
    tool: str
    args: dict[str, Any]
    description: str
    impact: str
    created_at: str
    expires_at: str
    chat_id: str
    user_id: str
    status: str
    outcome_message: str | None
    extra: dict[str, Any]


def _row_from_sql(raw: sqlite3.Row) -> ApprovalRow:
    args = json.loads(str(raw["args_json"]))
    if not isinstance(args, dict):
        args = {}
    extra_raw = raw["extra_json"]
    extra: dict[str, Any] = {}
    if extra_raw:
        try:
            parsed = json.loads(str(extra_raw))
            if isinstance(parsed, dict):
                extra = parsed
        except json.JSONDecodeError:
            extra = {}
    return ApprovalRow(
        id=str(raw["id"]),
        tool=str(raw["tool"]),
        args=args,
        description=str(raw["description"]),
        impact=str(raw["impact"]),
        created_at=str(raw["created_at"]),
        expires_at=str(raw["expires_at"]),
        chat_id=str(raw["chat_id"]),
        user_id=str(raw["user_id"]),
        status=str(raw["status"]),
        outcome_message=(
            str(raw["outcome_message"]) if raw["outcome_message"] is not None else None
        ),
        extra=extra,
    )


class ApprovalsStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._lock = threading.RLock()

    def _legacy_clear_chat(self, chat_id: str, *, locked: bool = False) -> None:
        def _run() -> None:
            self._conn.execute(
                f"DELETE FROM {_LEGACY_TABLE} WHERE chat_id=?",
                (str(chat_id),),
            )

        if locked:
            _run()
        else:
            with self._lock:
                _run()

    def _legacy_upsert_pending(
        self,
        *,
        chat_id: str,
        tool: str,
        created_at: str,
        payload: dict[str, Any],
        locked: bool = False,
    ) -> None:
        def _run() -> None:
            self._conn.execute(
                f"INSERT INTO {_LEGACY_TABLE} VALUES (?,?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET "
                "action_type=excluded.action_type,"
                "payload_json=excluded.payload_json,"
                "created_at=excluded.created_at",
                (
                    str(chat_id),
                    tool,
                    json.dumps(payload, sort_keys=True),
                    created_at,
                ),
            )

        if locked:
            _run()
        else:
            with self._lock:
                _run()

    @classmethod
    def open(
        cls,
        data_dir: Path | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> ApprovalsStore:
        return cls(connect(data_dir, db_path=db_path))

    def insert_pending(
        self,
        *,
        tool: str,
        args: dict[str, Any],
        description: str,
        impact: str,
        chat_id: str,
        user_id: str,
        extra: dict[str, Any] | None = None,
        approval_id: str | None = None,
        ttl_seconds: int | None = None,
    ) -> str:
        now = _utc_now()
        ttl = ttl_seconds if ttl_seconds is not None else default_approval_ttl_seconds()
        token = approval_id or secrets.token_urlsafe(24)
        extra_body = dict(extra or {})
        extra_body.setdefault("confirm_shown", False)
        with self._lock:
            self._conn.execute(
                "UPDATE approvals SET status=? WHERE chat_id=? AND status=?",
                (ApprovalStatus.DENIED.value, str(chat_id), ApprovalStatus.PENDING.value),
            )
            created = _iso(now)
            self._conn.execute(
                "INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    token,
                    tool,
                    json.dumps(args, sort_keys=True),
                    description,
                    impact,
                    created,
                    _iso(now + timedelta(seconds=ttl)),
                    str(chat_id),
                    str(user_id),
                    ApprovalStatus.PENDING.value,
                    None,
                    json.dumps(extra_body, sort_keys=True),
                ),
            )
            legacy_body = _legacy_payload(
                tool=tool,
                args=args,
                description=description,
                impact=impact,
                approval_id=token,
                extra=extra_body,
            )
            self._legacy_upsert_pending(
                chat_id=str(chat_id),
                tool=tool,
                created_at=created,
                payload=legacy_body,
                locked=True,
            )
            self._conn.commit()
        return token

    def get_by_id(self, approval_id: str) -> ApprovalRow | None:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE id=?", (str(approval_id),)
            ).fetchone()
        return _row_from_sql(raw) if raw else None

    def get_pending_for_chat(self, chat_id: str) -> ApprovalRow | None:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE chat_id=? AND status=? "
                "ORDER BY created_at DESC LIMIT 1",
                (str(chat_id), ApprovalStatus.PENDING.value),
            ).fetchone()
        return _row_from_sql(raw) if raw else None

    def get_latest_pending(self, chat_id: str, user_id: str) -> ApprovalRow | None:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE chat_id=? AND user_id=? AND status=? "
                "ORDER BY created_at DESC LIMIT 1",
                (str(chat_id), str(user_id), ApprovalStatus.PENDING.value),
            ).fetchone()
        if raw:
            return _row_from_sql(raw)
        return None

    def has_pending(self, chat_id: str) -> bool:
        return self.get_pending_for_chat(chat_id) is not None

    def update_extra(self, approval_id: str, extra: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE approvals SET extra_json=? WHERE id=?",
                (json.dumps(extra, sort_keys=True), str(approval_id)),
            )
            self._conn.commit()

    def _expire_if_needed(self, row: ApprovalRow, *, locked: bool = False) -> ApprovalRow:
        if row.status != ApprovalStatus.PENDING.value:
            return row
        if _parse_iso(row.expires_at) >= _utc_now():
            return row

        def _mark() -> None:
            self._conn.execute(
                "UPDATE approvals SET status=? WHERE id=? AND status=?",
                (ApprovalStatus.EXPIRED.value, row.id, ApprovalStatus.PENDING.value),
            )
            self._legacy_clear_chat(row.chat_id, locked=True)
            self._conn.commit()

        if locked:
            _mark()
        else:
            with self._lock:
                _mark()
        return ApprovalRow(
            **{**row.__dict__, "status": ApprovalStatus.EXPIRED.value},
        )

    def claim_for_execution(
        self,
        approval_id: str,
        *,
        chat_id: str,
        user_id: str,
    ) -> tuple[ClaimKind, ApprovalRow | None]:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE id=?", (str(approval_id),)
            ).fetchone()
            if raw is None:
                return "forged", None
            row = self._expire_if_needed(_row_from_sql(raw), locked=True)
            if row.chat_id != str(chat_id) or row.user_id != str(user_id):
                return "forged", row
            if row.status == ApprovalStatus.EXPIRED.value:
                return "expired", row
            if row.status == ApprovalStatus.EXECUTED.value:
                return "replay", row
            if row.status == ApprovalStatus.APPROVED.value:
                return "in_flight", row
            if row.status != ApprovalStatus.PENDING.value:
                return "gone", row
            cur = self._conn.execute(
                "UPDATE approvals SET status=? WHERE id=? AND status=?",
                (ApprovalStatus.APPROVED.value, row.id, ApprovalStatus.PENDING.value),
            )
            if cur.rowcount != 1:
                self._conn.commit()
                replay = self._conn.execute(
                    "SELECT * FROM approvals WHERE id=?", (str(approval_id),)
                ).fetchone()
                if replay is None:
                    return "forged", None
                replay_row = _row_from_sql(replay)
                if replay_row.status == ApprovalStatus.EXECUTED.value:
                    return "replay", replay_row
                if replay_row.status == ApprovalStatus.APPROVED.value:
                    return "in_flight", replay_row
                return "gone", replay_row
            self._conn.commit()
            approved = self.get_by_id(row.id)
            return "ok", approved

    def claim_latest_for_execution(
        self,
        *,
        chat_id: str,
        user_id: str,
    ) -> tuple[ClaimKind, ApprovalRow | None]:
        row = self.get_latest_pending(chat_id, user_id)
        if row is None:
            return "gone", None
        return self.claim_for_execution(row.id, chat_id=chat_id, user_id=user_id)

    def mark_executed(self, approval_id: str, outcome_message: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id FROM approvals WHERE id=?", (str(approval_id),)
            ).fetchone()
            cur = self._conn.execute(
                "UPDATE approvals SET status=?, outcome_message=? WHERE id=? AND status=?",
                (
                    ApprovalStatus.EXECUTED.value,
                    outcome_message,
                    str(approval_id),
                    ApprovalStatus.APPROVED.value,
                ),
            )
            if cur.rowcount != 1:
                self._conn.commit()
                return False
            if row is not None:
                self._legacy_clear_chat(str(row["chat_id"]), locked=True)
            self._conn.commit()
            return True

    def claim_for_deny(
        self,
        approval_id: str,
        *,
        chat_id: str,
        user_id: str,
    ) -> tuple[ClaimKind, ApprovalRow | None]:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE id=?", (str(approval_id),)
            ).fetchone()
            if raw is None:
                return "forged", None
            row = self._expire_if_needed(_row_from_sql(raw), locked=True)
            if row.chat_id != str(chat_id) or row.user_id != str(user_id):
                return "forged", row
            if row.status == ApprovalStatus.EXPIRED.value:
                return "expired", row
            if row.status == ApprovalStatus.DENIED.value:
                return "replay", row
            if row.status == ApprovalStatus.EXECUTED.value:
                return "gone", row
            if row.status != ApprovalStatus.PENDING.value:
                return "gone", row
            cur = self._conn.execute(
                "UPDATE approvals SET status=? WHERE id=? AND status=?",
                (ApprovalStatus.DENIED.value, row.id, ApprovalStatus.PENDING.value),
            )
            if cur.rowcount != 1:
                self._conn.commit()
                return "gone", self.get_by_id(approval_id)
            self._legacy_clear_chat(row.chat_id, locked=True)
            self._conn.commit()
            return "ok", self.get_by_id(row.id)

    def claim_latest_for_deny(
        self,
        *,
        chat_id: str,
        user_id: str,
    ) -> tuple[ClaimKind, ApprovalRow | None]:
        row = self.get_latest_pending(chat_id, user_id)
        if row is None:
            return "gone", None
        return self.claim_for_deny(row.id, chat_id=chat_id, user_id=user_id)
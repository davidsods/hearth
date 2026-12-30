"""SQLite-backed approval rows (HEA-239) in unified ``hearth.db`` (HEA-243)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from hearth_nb.flags import is_flag_enabled
from hearth_nb.store.db import lookup_hearth_handle, open_hearth_connection, resolve_hearth_db_path
from hearth_nb.store.migrate import apply_migrations

_LEGACY_TABLE = "pending_approvals"
CALENDAR_APPROVAL_TOOLS = frozenset({"create_event", "update_event"})
APPLE_NOTES_WRITE_ACTION = "write_apple_note"
PASSWORD_READ_ACTION = "read_password_manager"
PHOTO_LIST_ADD_ACTION = "add_photo_list_items"
ROUTINE_CHANGE_ACTION = "change_routine"
SHEET_EXPORT_ACTION = "export_sheet_summary"
PDF_TOOLKIT_ACTION = "save_pdf_copy"
IMAGE_TOOLKIT_ACTION = "save_image_copy"
DATA_EXPORT_ACTION = "export_hearth_data"
BILLS_LEDGER_ACTION = "change_bills_ledger"
UPKEEP_LOG_ACTION = "change_upkeep_log"
RECEIPT_VAULT_ACTION = "change_receipt_vault"
MEETING_FOLLOW_UP_ACTION = "meeting_follow_up"
SAVED_ARTICLE_DELETE_ACTION = "delete_saved_article"
DECISION_MATRIX_SAVE_ACTION = "save_decision_matrix"
TELEGRAM_VOICE_REVIEW_ACTION = "telegram_voice_review"
PERSISTED_ONLY_APPROVAL_TOOLS = CALENDAR_APPROVAL_TOOLS | {"send_outbound_message", APPLE_NOTES_WRITE_ACTION, PHOTO_LIST_ADD_ACTION}
PERSISTED_ONLY_APPROVAL_TOOLS |= {ROUTINE_CHANGE_ACTION, SHEET_EXPORT_ACTION, PDF_TOOLKIT_ACTION, IMAGE_TOOLKIT_ACTION, DATA_EXPORT_ACTION, BILLS_LEDGER_ACTION, UPKEEP_LOG_ACTION, RECEIPT_VAULT_ACTION, MEETING_FOLLOW_UP_ACTION, SAVED_ARTICLE_DELETE_ACTION, DECISION_MATRIX_SAVE_ACTION}
BROWSER_ARCHIVE_ACTION = "archive_browser_markdown"
BROWSER_ARCHIVE_TTL_SECONDS = 300
PERSISTED_ONLY_APPROVAL_TOOLS |= {BROWSER_ARCHIVE_ACTION, PASSWORD_READ_ACTION}
BROWSER_APPROVAL_TOOLS = frozenset({"browser_click", "browser_fill", "browser_submit"})
_NO_LEGACY_COPY_TOOLS = PERSISTED_ONLY_APPROVAL_TOOLS | BROWSER_APPROVAL_TOOLS | {TELEGRAM_VOICE_REVIEW_ACTION}
BROWSER_APPROVAL_TTL = 300
BROWSER_APPROVAL_EXPIRED = "That browser approval has expired. Request it again."
BROWSER_NOT_EXECUTED = "TOOL_ERROR: Browser action could not be verified. No action was run."
_BROWSER_PLANS: dict[str, dict[str, Any]] = {}
SEND_APPROVAL_TTL_SECONDS = 300
SCHEDULE_PAGE_WATCH_APPROVAL_TTL_SECONDS = 300
_SEND_APPROVAL_TTL_KEY = "send_approval_ttl_seconds"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    EXECUTED = "executed"


ClaimKind = Literal["ok", "forged", "expired", "gone", "replay", "in_flight", "send_unavailable"]

_STUCK_APPROVED_OUTCOME = (
    "That approval was interrupted before it finished. I did not run the action."
)


def default_approval_ttl_seconds() -> int:
    raw = os.environ.get("HEARTH_NB_APPROVAL_TTL_SECONDS", "").strip()
    if raw.isdigit():
        return max(60, int(raw))
    return 24 * 3600


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _browser_now() -> datetime:
    return datetime.now(timezone.utc)


def _plan_hash(plan: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _on_store_open(conn: sqlite3.Connection) -> None:
    """One-time safety work when the persisted store opens (flag may be on)."""
    _recover_stuck_approved_rows(conn)
    _migrate_legacy_pending(conn)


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
        tool = str(legacy["action_type"])
        if tool in PERSISTED_ONLY_APPROVAL_TOOLS:
            # Require a fresh request for legacy calendar and send approvals.
            continue
        try:
            payload = json.loads(str(legacy["payload_json"]))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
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


@dataclass(frozen=True)
class ApprovalActivityEntry:
    decided_at: str
    summary: str


def approval_deadline_elapsed(row: ApprovalRow) -> bool:
    if row.tool in BROWSER_APPROVAL_TOOLS:
        return _browser_now() >= _parse_iso(row.expires_at)
    if row.tool == "send_outbound_message":
        # A legacy copy can have the same TTL, but only the new insert path stamps it.
        if row.extra.get(_SEND_APPROVAL_TTL_KEY) != SEND_APPROVAL_TTL_SECONDS:
            return True
        deadline = min(
            _parse_iso(row.expires_at),
            _parse_iso(row.created_at) + timedelta(seconds=SEND_APPROVAL_TTL_SECONDS),
        )
        return _utc_now() >= deadline
    deadline, now = _parse_iso(row.expires_at), _utc_now()
    if row.tool in {"schedule_page_watch", APPLE_NOTES_WRITE_ACTION}:
        return now >= min(
            deadline,
            _parse_iso(row.created_at) + timedelta(seconds=SCHEDULE_PAGE_WATCH_APPROVAL_TTL_SECONDS),
        )
    return now >= deadline if row.tool in CALENDAR_APPROVAL_TOOLS | {PHOTO_LIST_ADD_ACTION} else now > deadline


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
    tool = str(raw["tool"])
    created_at = str(raw["created_at"])
    expires_at = str(raw["expires_at"])
    if tool in CALENDAR_APPROVAL_TOOLS and raw["status"] == ApprovalStatus.PENDING.value:
        from hearth_nb.calendar_write import _CALENDAR_APPROVAL_TTL_SECONDS

        # Older persisted calendar rows may have used the global TTL.
        deadline = _parse_iso(created_at) + timedelta(seconds=_CALENDAR_APPROVAL_TTL_SECONDS)
        expires_at = _iso(min(_parse_iso(expires_at), deadline))
    return ApprovalRow(
        id=str(raw["id"]),
        tool=tool,
        args=args,
        description=str(raw["description"]),
        impact=str(raw["impact"]),
        created_at=created_at,
        expires_at=expires_at,
        chat_id=str(raw["chat_id"]),
        user_id=str(raw["user_id"]),
        status=str(raw["status"]),
        outcome_message=(
            str(raw["outcome_message"]) if raw["outcome_message"] is not None else None
        ),
        extra=extra,
    )


def any_live_approval(conn: sqlite3.Connection) -> bool:
    """Read both approval formats without expiring or otherwise changing rows."""
    return conn.execute(
        "SELECT 1 FROM pending_approvals p WHERE NOT EXISTS "
        "(SELECT 1 FROM approvals a WHERE a.id=json_extract(p.payload_json, '$.action_id')) LIMIT 1"
    ).fetchone() is not None or any(
        not approval_deadline_elapsed(_row_from_sql(row))
        for row in conn.execute("SELECT * FROM approvals WHERE status='pending'")
    )


class ApprovalsStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        lock: threading.RLock | None = None,
    ) -> None:
        self._conn = conn
        self._lock = lock or threading.RLock()
        with self._lock:
            conn.create_function("hearth_browser_now", 0, lambda: _browser_now().isoformat(timespec="microseconds"))
            _on_store_open(self._conn)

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

    @contextmanager
    def supersede_persisted_on_legacy_save(self, chat_id: str) -> Iterator[None]:
        """Invalidate persisted-only approvals before saving a legacy request."""
        with self._lock, self._conn:
            self._supersede_browser(chat_id)
            placeholders = ",".join("?" for _ in PERSISTED_ONLY_APPROVAL_TOOLS)
            self._conn.execute(
                f"UPDATE approvals SET status=? WHERE chat_id=? AND status=? AND tool IN ({placeholders})",
                (
                    ApprovalStatus.DENIED.value,
                    str(chat_id),
                    ApprovalStatus.PENDING.value,
                    *PERSISTED_ONLY_APPROVAL_TOOLS,
                ),
            )
            # The legacy store may save on a separate connection.
            self._conn.commit()
            yield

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
        if db_path is not None and str(db_path) == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False, timeout=5.0)
            conn.row_factory = sqlite3.Row
            apply_migrations(conn)
            conn.commit()
            return cls(conn)

        if db_path is not None:
            path = Path(db_path).expanduser()
        elif data_dir is not None:
            path = resolve_hearth_db_path(Path(data_dir))
        else:
            raise ValueError("ApprovalsStore.open requires data_dir or db_path")

        shared = lookup_hearth_handle(path)
        if shared is not None:
            return cls(shared.conn, lock=shared.lock)
        conn = open_hearth_connection(path)
        shared = lookup_hearth_handle(path)
        if shared is not None:
            return cls(shared.conn, lock=shared.lock)
        return cls(conn)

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
        private_plan: dict[str, Any] | None = None,
    ) -> str:
        now = _utc_now()
        ttl = ttl_seconds if ttl_seconds is not None else default_approval_ttl_seconds()
        if tool == BROWSER_ARCHIVE_ACTION:
            ttl = BROWSER_ARCHIVE_TTL_SECONDS
        token = approval_id or secrets.token_urlsafe(24)
        extra_body = dict(extra or {})
        extra_body.pop("send_approved_at", None)
        extra_body.setdefault("confirm_shown", False)
        if tool == "send_outbound_message":
            extra_body[_SEND_APPROVAL_TTL_KEY] = ttl_seconds
        if private_plan is not None:
            now, ttl = _browser_now(), BROWSER_APPROVAL_TTL
            extra_body["plan_hash"] = _plan_hash(private_plan)
        with self._lock, self._conn:
            self._supersede_browser(chat_id)
            # Keep contact drafts from other senders in this chat pending.
            replacement_filter = ""
            replacement_args: tuple[str, ...] = ()
            if tool == "send_outbound_message":
                replacement_filter = (
                    " AND (user_id=? OR tool<>'send_outbound_message'"
                    " OR json_extract(args_json, '$.contact_draft_name') IS NULL)"
                )
                replacement_args = (str(user_id),)
            self._conn.execute(
                "UPDATE approvals SET status=? WHERE chat_id=? AND status=?" + replacement_filter,
                (ApprovalStatus.DENIED.value, str(chat_id), ApprovalStatus.PENDING.value, *replacement_args),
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
                    (now + timedelta(seconds=ttl)).isoformat(timespec="microseconds" if private_plan is not None else "auto"),
                    str(chat_id),
                    str(user_id),
                    ApprovalStatus.PENDING.value,
                    None,
                    json.dumps(extra_body, sort_keys=True),
                ),
            )
            if tool in _NO_LEGACY_COPY_TOOLS:
                self._legacy_clear_chat(str(chat_id), locked=True)
            else:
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
            if private_plan is not None:
                _BROWSER_PLANS[token] = private_plan
                timer = threading.Timer(ttl, _BROWSER_PLANS.pop, args=(token, None))
                timer.daemon = True
                timer.start()
        return token

    def _supersede_browser(self, chat_id: str, approval_id: str | None = None, *, check_expiry: bool = False) -> bool:
        rows = self._conn.execute(
            "UPDATE approvals SET status='denied', extra_json=json_set(extra_json, '$.invalidated_at', ?) "
            "WHERE chat_id=? AND status='pending' AND tool IN (?,?,?) AND id=coalesce(?,id) "
            "AND (NOT ? OR expires_at>hearth_browser_now()) RETURNING id",
            (_browser_now().isoformat(timespec="microseconds"), str(chat_id), *BROWSER_APPROVAL_TOOLS,
             approval_id, check_expiry),
        ).fetchall()
        for (approval_id,) in rows:
            _BROWSER_PLANS.pop(approval_id, None)
        return bool(rows)

    def browser_confirmation_id(self, chat_id: str, reply_to: int | None, *, replaced: bool = False) -> str | None:
        if reply_to is not None:
            predicate = "? IN (SELECT value FROM json_each(extra_json, '$.send_confirm_message_ids'))"
        elif replaced:
            predicate = "? IS NULL AND status IN ('denied','expired')"
        else:
            predicate = ("? IS NULL AND status='denied' AND expires_at>hearth_browser_now() "
                         "AND json_extract(extra_json, '$.confirm_delivered_at') IS NOT NULL")
        with self._lock:
            row = self._conn.execute(
                f"SELECT id FROM approvals WHERE chat_id=? AND tool IN (?,?,?) AND {predicate} ORDER BY rowid DESC LIMIT 1",
                (str(chat_id), *BROWSER_APPROVAL_TOOLS, reply_to),
            ).fetchone()
        return str(row[0]) if row else None

    def get_by_id(self, approval_id: str) -> ApprovalRow | None:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE id=?", (str(approval_id),)
            ).fetchone()
        return _row_from_sql(raw) if raw else None

    def get_pending_for_chat(self, chat_id: str, *, approval_id: str | None = None) -> ApprovalRow | None:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE chat_id=? AND status=? AND id=coalesce(?,id) "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (str(chat_id), ApprovalStatus.PENDING.value, approval_id),
            ).fetchone()
            row = _row_from_sql(raw) if raw else None
            if row is not None and row.tool == APPLE_NOTES_WRITE_ACTION:
                row = self._expire_if_needed(row, locked=True)
            return row if row is not None and row.status == ApprovalStatus.PENDING.value else None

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

    def list_approval_activity(
        self, *, chat_id: str, user_id: str
    ) -> list[ApprovalActivityEntry]:
        """Read recorded decisions for this requester in this chat."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT json_extract(extra_json, '$.send_approved_at') AS decided_at "
                "FROM approvals WHERE chat_id=? AND user_id=? AND tool='send_outbound_message' "
                "AND decided_at IS NOT NULL ORDER BY decided_at DESC, id DESC",
                (str(chat_id), str(user_id)),
            ).fetchall()
        return [
            ApprovalActivityEntry(row["decided_at"], "Approved sending a message once")
            for row in rows
        ]

    def latest_run_shortcut_id(self, chat_id: str) -> str | None:
        """Most recent ``run_shortcut`` row for a chat (any status), for eval id tracking."""
        with self._lock:
            raw = self._conn.execute(
                "SELECT id FROM approvals WHERE chat_id=? AND tool=? "
                "ORDER BY created_at DESC LIMIT 1",
                (str(chat_id), "run_shortcut"),
            ).fetchone()
        return str(raw[0]) if raw else None

    def update_extra(self, approval_id: str, extra: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE approvals SET extra_json=? WHERE id=?",
                (json.dumps(extra, sort_keys=True), str(approval_id)),
            )
            self._conn.commit()

    def store_confirm_message_id(self, approval_id: str, message_id: str) -> None:
        # Update the compatibility field without overwriting concurrent delivery receipts.
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE approvals SET extra_json=json_set(extra_json, '$.confirm_message_id', ?) "
                "WHERE id=? AND status=?",
                (message_id, approval_id, ApprovalStatus.PENDING.value),
            )

    @staticmethod
    def record_confirm_delivery(
        extra: dict[str, Any],
        delivered_at: str,
        message_ids: list[int] | None,
    ) -> bool:
        """Mark the prompt delivered; ``message_ids`` are Telegram closing chunks.

        The earliest closing chunk id is the bare-yes cutoff.
        """
        if extra.get("confirm_shown") is True and not message_ids:
            return False
        extra["confirm_shown"] = True
        if not extra.get("confirm_delivered_at"):
            extra["confirm_delivered_at"] = delivered_at
        if message_ids:
            ids = extra.get("send_confirm_message_ids", [])
            reply_ids = list(dict.fromkeys([*ids, *message_ids]))
            extra["send_confirm_message_ids"] = reply_ids
            extra["send_confirm_delivered_message_id"] = min(reply_ids)
        return True

    def mark_confirm_delivered_if_pending(
        self,
        approval_id: str,
        *,
        chat_id: str,
        user_id: str,
        delivered_at: str,
        message_ids: list[int] | None = None,
        typed_calendar_reply: bool = False,
    ) -> bool:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            raw = self._conn.execute(
                "SELECT extra_json, status, chat_id, user_id, tool, expires_at FROM approvals WHERE id=?",
                (str(approval_id),),
            ).fetchone()
            if raw is None:
                return False
            browser = raw["tool"] in BROWSER_APPROVAL_TOOLS
            if (
                raw["status"] != ApprovalStatus.PENDING.value
                or str(raw["chat_id"]) != str(chat_id)
                or str(raw["user_id"]) != str(user_id)
            ):
                return False
            extra = json.loads(str(raw["extra_json"]))
            if not isinstance(extra, dict):
                extra = {}
            if browser:
                if not message_ids or not user_id:
                    return False
                delivered_at = _browser_now().isoformat(timespec="microseconds")
            if typed_calendar_reply:
                # A keyboard-free reply target does not change the original delivery state.
                # The approval can expire while Telegram is sending the chunks.
                if (
                    raw["tool"] not in CALENDAR_APPROVAL_TOOLS
                    or not message_ids
                    or _utc_now() >= _parse_iso(raw["expires_at"])
                ):
                    return False
                ids = extra.get("calendar_typed_reply_message_ids", [])
                extra["calendar_typed_reply_message_ids"] = list(dict.fromkeys([*ids, *message_ids]))
            elif not self.record_confirm_delivery(extra, delivered_at, message_ids):
                return False
            cur = self._conn.execute(
                "UPDATE approvals SET extra_json=? WHERE id=? AND status=? "
                "AND chat_id=? AND user_id=?",
                (
                    json.dumps(extra, sort_keys=True),
                    str(approval_id),
                    ApprovalStatus.PENDING.value,
                    str(chat_id),
                    str(user_id),
                ),
            )
            return cur.rowcount == 1

    def _expire_if_needed(self, row: ApprovalRow, *, locked: bool = False) -> ApprovalRow:
        if row.status != ApprovalStatus.PENDING.value:
            return row
        if not approval_deadline_elapsed(row):
            return row

        def _mark() -> None:
            self._conn.execute(
                "UPDATE approvals SET status=? WHERE id=? AND status=?",
                (ApprovalStatus.EXPIRED.value, row.id, ApprovalStatus.PENDING.value),
            )
            _BROWSER_PLANS.pop(row.id, None)
            if row.tool not in _NO_LEGACY_COPY_TOOLS:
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
        send_executor_available: bool = True,
        password_reply: bool = False,
    ) -> tuple[ClaimKind, ApprovalRow | None]:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE id=?", (str(approval_id),)
            ).fetchone()
            if raw is None:
                return "forged", None
            if raw["tool"] in BROWSER_APPROVAL_TOOLS:
                return "forged", None
            if password_reply != (raw["tool"] == PASSWORD_READ_ACTION):
                return "forged", None
            row = _row_from_sql(raw)
            if password_reply and (
                not user_id or not row.extra.get("confirm_delivered_at")
            ):
                return "forged", None
            row = self._expire_if_needed(row, locked=True)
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
            if row.tool == "send_outbound_message" and not send_executor_available:
                return "send_unavailable", row
            decided_at = None
            if row.tool == "send_outbound_message" and is_flag_enabled(
                "HEARTH_NB_APPROVAL_ACTIVITY_ENABLED"
            ):
                decided_at = _iso(_utc_now())
            cur = self._conn.execute(
                "UPDATE approvals SET status=?, extra_json=CASE WHEN ? IS NULL THEN extra_json "
                "ELSE json_set(extra_json, '$.send_approved_at', ?) END WHERE id=? AND status=?",
                (
                    ApprovalStatus.APPROVED.value, decided_at, decided_at, row.id,
                    ApprovalStatus.PENDING.value,
                ),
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

    def claim_browser(
        self, approval_id: str, chat_id: str, user_id: str, *, bound: bool, message_id: int | None,
        reply_to_message_id: int | None, expire_pending: bool = True,
    ) -> str | dict[str, Any]:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            plan = _BROWSER_PLANS.get(approval_id)
            try:
                digest = _plan_hash(plan) if plan is not None else None
            except (TypeError, ValueError):
                digest = None
            inbound = type(message_id) is int and message_id > 0
            cur = self._conn.execute(
                """UPDATE approvals SET status='claimed', outcome_message=?
                   WHERE id=? AND chat_id=? AND user_id=? AND user_id<>'' AND status='pending' AND tool IN (?,?,?)
                     AND expires_at>hearth_browser_now() AND json_extract(extra_json, '$.plan_hash')=?
                     AND json_extract(extra_json, '$.confirm_delivered_at') IS NOT NULL
                     AND json_extract(extra_json, '$.send_confirm_delivered_message_id')>0
                     AND ? AND (? IN (SELECT value FROM json_each(extra_json, '$.send_confirm_message_ids'))
                       OR (? IS NULL AND (? OR (?>json_extract(extra_json, '$.send_confirm_delivered_message_id')
                       AND NOT EXISTS (SELECT 1 FROM approvals AS changed
                         WHERE changed.chat_id=approvals.chat_id AND changed.status='denied'
                           AND json_extract(changed.extra_json, '$.invalidated_at') IS NOT NULL
                           AND (json_extract(changed.extra_json, '$.confirm_delivered_at') IS NOT NULL
                                OR json_extract(changed.extra_json, '$.invalidated_at')>
                                   json_extract(approvals.extra_json, '$.confirm_delivered_at')))))))""",
                (None, approval_id, chat_id, user_id, *BROWSER_APPROVAL_TOOLS,
                 digest, inbound, reply_to_message_id, reply_to_message_id, bound, message_id),
            )
            if cur.rowcount == 1:
                if bound:
                    # Resolve ambiguity while retaining the old confirmations' reply targets.
                    self._conn.execute(
                        "UPDATE approvals SET extra_json=json_remove(extra_json, '$.invalidated_at') "
                        "WHERE chat_id=? AND status='denied' AND json_extract(extra_json, '$.invalidated_at') IS NOT NULL",
                        (chat_id,),
                    )
                return _BROWSER_PLANS.pop(approval_id, plan)
            row = self.get_by_id(approval_id)
            if row is None or row.chat_id != chat_id or row.user_id != user_id or not user_id:
                return "That browser confirmation does not match the requesting sender."
            if expire_pending:
                row = self._expire_if_needed(row, locked=True)
            elif row.status == ApprovalStatus.PENDING.value and approval_deadline_elapsed(row):
                return BROWSER_APPROVAL_EXPIRED
            if row.status == ApprovalStatus.EXPIRED.value:
                return BROWSER_APPROVAL_EXPIRED
            if row.status != ApprovalStatus.PENDING.value:
                return "That browser approval is no longer pending. Request it again and reply yes:<id>."
            if digest is None or digest != row.extra.get("plan_hash"):
                return "TOOL_ERROR: That browser plan is missing or has changed. Cancel it and request it again."
            if not row.extra.get("confirm_delivered_at"):
                return "That browser confirmation has not been delivered."
            return f"Review the delivered browser confirmation and reply yes:{approval_id} through Telegram."

    def record_browser_outcome(self, approval_id: str, message: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE approvals SET outcome_message=? WHERE id=? AND status='claimed'", (message, approval_id))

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
                "SELECT chat_id, tool FROM approvals WHERE id=?", (str(approval_id),)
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
            if row is not None and row["tool"] not in PERSISTED_ONLY_APPROVAL_TOOLS:
                self._legacy_clear_chat(str(row["chat_id"]), locked=True)
            self._conn.commit()
            return True

    def claim_for_deny(
        self,
        approval_id: str,
        *,
        chat_id: str,
        user_id: str,
        expire_pending: bool = True,
    ) -> tuple[ClaimKind, ApprovalRow | None]:
        with self._lock:
            raw = self._conn.execute(
                "SELECT * FROM approvals WHERE id=?", (str(approval_id),)
            ).fetchone()
            if raw is None:
                return "forged", None
            row = _row_from_sql(raw)
            if expire_pending:
                row = self._expire_if_needed(row, locked=True)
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
            if row.tool in BROWSER_APPROVAL_TOOLS:
                denied = self._supersede_browser(row.chat_id, row.id, check_expiry=not expire_pending)
                self._conn.commit()
                current = self.get_by_id(approval_id)
                if (not expire_pending and not denied and current is not None
                        and current.status == ApprovalStatus.PENDING.value and approval_deadline_elapsed(current)):
                    return "expired", current
                return ("ok" if denied else "gone"), current
            cur = self._conn.execute(
                "UPDATE approvals SET status=? WHERE id=? AND status=?",
                (ApprovalStatus.DENIED.value, row.id, ApprovalStatus.PENDING.value),
            )
            if cur.rowcount != 1:
                self._conn.commit()
                return "gone", self.get_by_id(approval_id)
            if row.tool not in PERSISTED_ONLY_APPROVAL_TOOLS:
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

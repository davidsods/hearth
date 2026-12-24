"""Local undo journal in ``hearth.db`` (HEA-104, stdlib SQLite only)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from hearth_nb.document_memory import PreferenceFact, hearth_db_store
from hearth_nb.store.db import get_hearth_db, lookup_hearth_handle, open_hearth_connection, resolve_hearth_db_path
from hearth_nb.lists.runtime import get_lists_store
from hearth_nb.reminders.runtime import Reminder, get_reminder_service

logger = logging.getLogger(__name__)

HEARTH_NB_UNDO_ENABLED_ENV = "HEARTH_NB_UNDO_ENABLED"
_UNDO_WINDOW = timedelta(hours=24)
_MSG_NOTHING = "Nothing to undo."
_MSG_UNSEND = "I can't unsend messages or other actions that don't have a safe reverse."
_MSG_FAILED = "I couldn't undo the last action. Nothing was changed."
_MSG_LIST_CONFLICT = "I couldn't undo the last action because a matching item already exists on the list. Nothing was changed."


def undo_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_UNDO_ENABLED_ENV)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class JournalRow:
    id: str
    chat_id: str
    action_type: str
    forward_json: str
    inverse_json: str
    created_at: str
    undone_at: str | None
    source_message_id: str | None
    undoable: bool


class ActionJournalStore:
    """Undo journal tables live in ``hearth.db`` next to preferences."""

    def __init__(self, db_path: Path) -> None:
        self.path = db_path.expanduser()
        shared = lookup_hearth_handle(self.path)
        if shared is not None:
            self._lock = shared.lock
            self._conn = shared.conn
        else:
            self._conn = open_hearth_connection(self.path)
            self._lock = threading.RLock()

    def record(
        self,
        *,
        chat_id: str,
        action_type: str,
        forward: dict[str, Any],
        inverse: dict[str, Any] | None,
        source_message_id: str | None = None,
        undoable: bool = True,
        action_id: str | None = None,
    ) -> str | None:
        if source_message_id:
            with self._lock:
                row = self._conn.execute(
                    "SELECT id FROM action_journal WHERE source_message_id=?",
                    (source_message_id,),
                ).fetchone()
            if row:
                return str(row["id"])
        aid = action_id or str(uuid.uuid4())
        inv = json.dumps(inverse or {}, ensure_ascii=False)
        fwd = json.dumps(forward, ensure_ascii=False)
        created = _utc_now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO action_journal "
                "(id, chat_id, action_type, forward_json, inverse_json, created_at, "
                "source_message_id, undoable) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET forward_json=excluded.forward_json, "
                "inverse_json=excluded.inverse_json",
                (
                    aid,
                    str(chat_id),
                    action_type,
                    fwd,
                    inv,
                    created,
                    source_message_id,
                    1 if undoable else 0,
                ),
            )
            self._conn.commit()
        return aid

    def _row(self, raw: sqlite3.Row | None) -> JournalRow | None:
        if raw is None:
            return None
        return JournalRow(
            id=str(raw["id"]),
            chat_id=str(raw["chat_id"]),
            action_type=str(raw["action_type"]),
            forward_json=str(raw["forward_json"]),
            inverse_json=str(raw["inverse_json"]),
            created_at=str(raw["created_at"]),
            undone_at=str(raw["undone_at"]) if raw["undone_at"] else None,
            source_message_id=(
                str(raw["source_message_id"]) if raw["source_message_id"] else None
            ),
            undoable=bool(raw["undoable"]),
        )

    def newest_open(self, chat_id: str, *, undoable_only: bool = False,
                    include_organize: bool = True, include_other: bool = True) -> JournalRow | None:
        cutoff = (datetime.now(timezone.utc) - _UNDO_WINDOW).replace(microsecond=0)
        extra = "AND undoable=1" if undoable_only else ""
        with self._lock:
            raw = self._conn.execute(
                f"""
                SELECT * FROM action_journal
                WHERE chat_id=? AND undone_at IS NULL
                  AND datetime(created_at) >= datetime(?)
                  {extra}
                  AND CASE WHEN action_type='file_organize' THEN ? ELSE ? END
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (str(chat_id), cutoff.isoformat(), include_organize, include_other),
            ).fetchone()
        return self._row(raw)

    def mark_undone(self, action_id: str) -> bool:
        ts = _utc_now()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE action_journal SET undone_at=? WHERE id=? AND undone_at IS NULL",
                (ts, action_id),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def undo_turn_reply(self, source_message_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT reply_text FROM undo_turn_log WHERE source_message_id=?",
                (source_message_id,),
            ).fetchone()
        return str(row["reply_text"]) if row else None

    def save_undo_turn(self, *, source_message_id: str, chat_id: str, reply_text: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO undo_turn_log (source_message_id, chat_id, reply_text, created_at) "
                "VALUES (?,?,?,?) ON CONFLICT(source_message_id) DO NOTHING",
                (source_message_id, str(chat_id), reply_text, _utc_now()),
            )
            self._conn.commit()


_STORES: dict[str, ActionJournalStore] = {}
_STORE_LOCK = threading.Lock()


def _journal_db_path(data_dir: Path | None = None) -> Path:
    override = os.environ.get("HEARTH_HEARTH_DB", "").strip()
    if override:
        return Path(override).expanduser()
    if data_dir is not None:
        return resolve_hearth_db_path(data_dir)
    from hearth_nb.app import load_settings

    return resolve_hearth_db_path(load_settings().data_dir)


def journal_store(data_dir: Path | None = None) -> ActionJournalStore:
    db_path = _journal_db_path(data_dir)
    if data_dir is not None:
        get_hearth_db(data_dir)
    elif os.environ.get("HEARTH_DATA_DIR"):
        get_hearth_db(Path(os.environ["HEARTH_DATA_DIR"]).expanduser())
    key = str(db_path.resolve())
    with _STORE_LOCK:
        store = _STORES.get(key)
        if store is None:
            store = ActionJournalStore(db_path)
            _STORES[key] = store
        return store


def reset_journal_store_for_tests() -> None:
    with _STORE_LOCK:
        _STORES.clear()


def _pref_from_dict(data: dict[str, Any] | None) -> PreferenceFact | None:
    if not data:
        return None
    return PreferenceFact(
        key=str(data["key"]),
        value=str(data["value"]),
        source=str(data.get("source") or "user"),
        updated_at=str(data.get("updated_at") or _utc_now()),
    )


def _pref_to_dict(fact: PreferenceFact | None) -> dict[str, Any] | None:
    if fact is None:
        return None
    return {
        "key": fact.key,
        "value": fact.value,
        "source": fact.source,
        "updated_at": fact.updated_at,
    }


def record_preference_save(
    *,
    chat_id: str,
    key: str,
    prior: PreferenceFact | None,
    source_message_id: str | None = None,
    data_dir: Path | None = None,
) -> None:
    if not undo_enabled():
        return
    store = journal_store(data_dir)
    payload = {"key": key, "prior": _pref_to_dict(prior)}
    store.record(
        chat_id=chat_id,
        action_type="preference_save",
        forward=payload,
        inverse=payload,
        source_message_id=source_message_id,
    )


def record_preference_forget(
    *,
    chat_id: str,
    prior: PreferenceFact,
    source_message_id: str | None = None,
    data_dir: Path | None = None,
) -> None:
    if not undo_enabled():
        return
    store = journal_store(data_dir)
    store.record(
        chat_id=chat_id,
        action_type="preference_forget",
        forward={"key": prior.key},
        inverse=_pref_to_dict(prior),
        source_message_id=source_message_id,
    )


def record_list_add(
    *,
    chat_id: str,
    list_name: str,
    items: list[str],
    source_message_id: str | None = None,
) -> None:
    if not undo_enabled() or not items:
        return
    journal_store().record(
        chat_id=chat_id,
        action_type="list_add",
        forward={"list_name": list_name, "items": items},
        inverse={"list_name": list_name, "items": items},
        source_message_id=source_message_id,
    )


def record_list_remove(
    *,
    chat_id: str,
    list_name: str,
    items: list[str],
    snapshot: dict[str, Any] | None = None,
    source_message_id: str | None = None,
) -> None:
    if not undo_enabled() or not items:
        return
    journal_store().record(
        chat_id=chat_id,
        action_type="list_remove",
        forward={"list_name": list_name, "items": items},
        inverse={"list_name": list_name, "items": items, **(snapshot or {})},
        source_message_id=source_message_id,
    )


def record_list_clear(
    *,
    chat_id: str,
    list_name: str,
    list_label: str,
    items: list[str],
    snapshot: dict[str, Any] | None = None,
    source_message_id: str | None = None,
) -> None:
    if not undo_enabled() or not items:
        return
    journal_store().record(
        chat_id=chat_id,
        action_type="list_clear",
        forward={"list_name": list_name, "list_label": list_label, "items": items},
        inverse={"list_name": list_name, "list_label": list_label, "items": items, **(snapshot or {})},
        source_message_id=source_message_id,
    )


def record_reminder_create(
    *,
    chat_id: str,
    reminder: Reminder,
    source_message_id: str | None = None,
) -> None:
    if not undo_enabled():
        return
    payload = {
        "id": reminder.id,
        "source_message_id": reminder.source_message_id,
        "chat_id": reminder.chat_id,
        "text": reminder.text,
        "due_at_utc": reminder.due_at_utc,
        "tz": reminder.tz,
        "status": reminder.status,
        "created_at": reminder.created_at,
    }
    journal_store().record(
        chat_id=chat_id,
        action_type="reminder_create",
        forward=payload,
        inverse=payload,
        source_message_id=source_message_id,
    )


def record_reminder_cancel(
    *,
    chat_id: str,
    prior: Reminder,
    source_message_id: str | None = None,
) -> None:
    if not undo_enabled():
        return
    payload = {
        "id": prior.id,
        "source_message_id": prior.source_message_id,
        "chat_id": prior.chat_id,
        "text": prior.text,
        "due_at_utc": prior.due_at_utc,
        "tz": prior.tz,
        "status": prior.status,
        "created_at": prior.created_at,
    }
    journal_store().record(
        chat_id=chat_id,
        action_type="reminder_cancel",
        forward={"id": prior.id},
        inverse=payload,
        source_message_id=source_message_id,
    )


def upsert_file_organize_undo(
    *,
    approval_id: str,
    chat_id: str,
    inverse_steps: list[dict[str, Any]],
    forward_summary: str = "",
) -> None:
    from hearth_nb.file_organize_config import file_organize_undo_enabled

    if file_organize_undo_enabled() and inverse_steps:
        journal_store().record(
            action_id=f"file-organize:{approval_id}",
            chat_id=chat_id,
            action_type="file_organize",
            forward={"summary": forward_summary[:500]},
            inverse={"steps": inverse_steps},
        )


def record_non_undoable(
    *,
    chat_id: str,
    action_type: str,
    forward: dict[str, Any],
    source_message_id: str | None = None,
) -> None:
    if not undo_enabled():
        return
    journal_store().record(
        chat_id=chat_id,
        action_type=action_type,
        forward=forward,
        inverse={},
        source_message_id=source_message_id,
        undoable=False,
    )


def _memory_store(data_dir: Path | None) -> HearthDbStore:
    if data_dir is not None:
        return hearth_db_store(data_dir)
    dd = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    return hearth_db_store(dd)


def _apply_preference_inverse(inv: dict[str, Any], *, data_dir: Path | None) -> bool:
    mem = _memory_store(data_dir)
    key = str(inv.get("key") or "").strip()
    if not key:
        return False
    prior = _pref_from_dict(inv.get("prior"))  # type: ignore[arg-type]
    if prior is None:
        return mem.delete_preference(key)
    mem.set_preference(prior.key, prior.value, source=prior.source)
    return True


def _apply_list_inverse(inv: dict[str, Any], *, action_type: str, data_dir: Path | None) -> bool:
    store = get_lists_store()
    chat_id = str(inv.get("chat_id") or "")
    list_name = str(inv.get("list_name") or "")
    items = [str(x) for x in (inv.get("items") or []) if str(x).strip()]
    if not chat_id or not list_name:
        chat_id = chat_id or "hearth-nb"
    if action_type == "list_add":
        # Historical names encode the exact write key. Two legacy keys can differ only by apostrophe style.
        store.remove_items_by_key(chat_id, list_name.strip().lower(), items)
        return True
    if action_type in {"list_remove", "list_clear"}:
        if "rows" in inv:
            from types import SimpleNamespace
            if not store.restore_items(inv["rows"], inv["reminders"]):
                return False
            if inv["reminders"]:
                dd = data_dir or Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
                if service := get_reminder_service(SimpleNamespace(data_dir=dd), for_delivery=True):
                    for data in inv["reminders"]:
                        if data["status"] == "pending" and service._can_schedule(reminder := Reminder(**data)):
                            service._schedule(reminder)
            return True
        return store.restore_legacy_items(chat_id=chat_id, list_name=list_name, items=items)
    return False


def _apply_reminder_inverse(inv: dict[str, Any], *, action_type: str, data_dir: Path) -> bool:
    from types import SimpleNamespace

    svc = get_reminder_service(SimpleNamespace(data_dir=data_dir))
    if svc is None:
        return False
    if action_type == "reminder_create":
        rid = str(inv.get("id") or "")
        row = svc.store.get(rid)
        if row is None or row.status != "pending":
            return False
        svc.unschedule(rid)
        svc.store.set_status(rid, "canceled")
        return True
    if action_type == "reminder_cancel":
        row = Reminder(
            id=str(inv["id"]),
            source_message_id=str(inv["source_message_id"]),
            chat_id=str(inv["chat_id"]),
            text=str(inv["text"]),
            due_at_utc=str(inv["due_at_utc"]),
            tz=str(inv["tz"]),
            status="pending",
            created_at=str(inv["created_at"]),
        )
        svc.store.upsert(row)
        svc._schedule(row)
        return True
    return False


def _describe_undo(row: JournalRow, forward: dict[str, Any]) -> str:
    t = row.action_type
    if t == "preference_save":
        prior = _pref_from_dict(forward.get("prior"))  # type: ignore[arg-type]
        key = str(forward.get("key") or "")
        if prior is None:
            return f"Undid: removed saved preference {key}."
        return f"Undid: restored preference {prior.key}={prior.value}."
    if t == "preference_forget":
        prior = _pref_from_dict(json.loads(row.inverse_json or "{}"))
        if prior:
            return f"Undid: restored preference {prior.key}={prior.value}."
        return "Undid: restored a forgotten preference."
    if t == "list_add":
        return (
            f"Undid: removed {len(forward.get('items') or [])} item(s) from "
            f"{forward.get('list_name')}."
        )
    if t == "list_remove":
        return (
            f"Undid: put back {len(forward.get('items') or [])} item(s) on "
            f"{forward.get('list_name')}."
        )
    if t == "list_clear":
        n = len(forward.get("items") or [])
        return f"Undid: restored {n} item(s) to {forward.get('list_label') or forward.get('list_name')}."
    if t == "reminder_create":
        return f"Undid: canceled reminder “{forward.get('text', '')}”."
    if t == "reminder_cancel":
        inv = json.loads(row.inverse_json or "{}")
        return f"Undid: re-opened reminder “{inv.get('text', '')}”."
    if t == "file_organize":
        return "Undid: restored files from the organize plan."
    if t == "send_outbound_message":
        return _MSG_UNSEND
    return _MSG_FAILED


def apply_inverse(row: JournalRow, *, data_dir: Path | None = None) -> bool:
    if not row.undoable:
        return False
    inv = json.loads(row.inverse_json or "{}")
    if row.action_type == "preference_forget":
        mem = _memory_store(data_dir)
        prior = _pref_from_dict(inv)
        if prior is None:
            return False
        mem.set_preference(prior.key, prior.value, source=prior.source)
        return True
    if row.action_type.startswith("preference"):
        return _apply_preference_inverse(inv, data_dir=data_dir)
    if row.action_type.startswith("list_"):
        inv = {**inv, "chat_id": row.chat_id}
        return _apply_list_inverse(inv, action_type=row.action_type, data_dir=data_dir)
    if row.action_type.startswith("reminder_"):
        dd = data_dir or Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
        return _apply_reminder_inverse(inv, action_type=row.action_type, data_dir=dd)
    if row.action_type == "file_organize":
        from hearth_nb.file_organize_exec import apply_organize_undo_steps
        from hearth_nb.file_organize_config import file_organize_undo_enabled

        if not file_organize_undo_enabled():
            return False

        steps = inv.get("steps") if isinstance(inv, dict) else None
        if not isinstance(steps, list):
            return False
        try:
            apply_organize_undo_steps(steps)
            return True
        except Exception:
            logger.exception("file organize undo failed")
            return False
    return False


def undo_selected_action(
    store: ActionJournalStore, row: JournalRow | None, *, data_dir: Path | None = None
) -> str:
    """Apply the legacy inverse for the journal selection made by the caller."""
    if row is None:
        return _MSG_NOTHING
    if not row.undoable:
        store.mark_undone(row.id)
        return _MSG_UNSEND

    forward = json.loads(row.forward_json)
    ok = apply_inverse(row, data_dir=data_dir)
    if not ok and row.action_type in {"list_remove", "list_clear"}:
        return _MSG_LIST_CONFLICT
    if not ok or not store.mark_undone(row.id):
        return _MSG_FAILED
    return _describe_undo(row, forward)


def undo_newest_action(
    *,
    chat_id: str,
    source_message_id: str | None = None,
    data_dir: Path | None = None,
) -> str:
    from hearth_nb.file_organize_config import file_organize_undo_enabled

    if not undo_enabled() and not file_organize_undo_enabled():
        raise RuntimeError("undo disabled")
    store = journal_store(data_dir)
    if source_message_id:
        cached = store.undo_turn_reply(source_message_id)
        if cached is not None:
            return cached

    row = store.newest_open(
        chat_id, include_organize=file_organize_undo_enabled(), include_other=undo_enabled()
    )
    reply = undo_selected_action(store, row, data_dir=data_dir)

    if source_message_id:
        store.save_undo_turn(
            source_message_id=source_message_id, chat_id=chat_id, reply_text=reply
        )
    return reply

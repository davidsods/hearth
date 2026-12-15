"""Synthetic Mail.app mailbox for test lanes (HEA-299). Read + draft save only."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from hearth_nb.mail.runtime import (
    MailListResult,
    MailMessageRow,
    _mail_denied_copy,
    _row_with_snippet,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]

_TRUTHY = frozenset({"1", "true", "yes", "on"})

_FIXTURE_ENV = "HEARTH_NB_MAIL_FIXTURE"
_OUTBOX_ENV = "HEARTH_NB_MAIL_FIXTURE_OUTBOX"
_TEST_LANE_ENV = "HEARTH_NB_TEST_LANE"
_TEST_DAEMON_ENV = "HEARTH_NB_TEST_DAEMON"


def mail_fixture_path_configured() -> bool:
    return bool((os.environ.get(_FIXTURE_ENV) or "").strip())


def test_lane_marker_active() -> bool:
    for name in (_TEST_LANE_ENV, _TEST_DAEMON_ENV):
        val = (os.environ.get(name) or "").strip().lower()
        if val in _TRUTHY:
            return True
    return False


def validate_mail_fixture_env() -> None:
    """Refuse process startup when fixture mail is set outside a test lane."""
    if not mail_fixture_path_configured():
        return
    if test_lane_marker_active():
        return
    raise ValueError(
        f"{_FIXTURE_ENV} is set but this process is not on a test lane. "
        f"Set {_TEST_LANE_ENV}=1 (or run under the test daemon with "
        f"{_TEST_DAEMON_ENV}) before pointing at a fixture mailbox. Refusing to start."
    )


def resolve_mail_fixture_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (_REPO_ROOT / path).resolve()
    return path


def _load_mailbox(path: Path) -> tuple[MailMessageRow, ...]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read mailbox fixture {path}: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError(f"mailbox fixture must be a JSON list: {path}")
    rows: list[MailMessageRow] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        rows.append(
            MailMessageRow(
                str(item.get("message_id") or ""),
                str(item.get("sender") or ""),
                str(item.get("subject") or ""),
                str(item.get("date") or ""),
                body=str(item.get("body") or ""),
            )
        )
    return tuple(rows)


def _outbox_path(data_dir: Path) -> Path:
    override = (os.environ.get(_OUTBOX_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    return Path(data_dir) / "mail_fixture_outbox.json"


def _read_outbox(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"drafts": {}}
    if not isinstance(raw, dict):
        return {"drafts": {}}
    drafts = raw.get("drafts")
    if not isinstance(drafts, dict):
        return {"drafts": {}}
    return {"drafts": drafts}


def _write_outbox(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


class FixtureMailBackend:
    """In-memory mailbox fixture + JSON draft outbox (no transmit path)."""

    def __init__(self, *, mailbox_path: Path, data_dir: Path) -> None:
        self._mailbox_path = mailbox_path
        self._outbox_path = _outbox_path(data_dir)

    def _messages(self) -> tuple[MailMessageRow, ...]:
        return _load_mailbox(self._mailbox_path)

    @staticmethod
    def _list_header_row(row: MailMessageRow) -> MailMessageRow:
        snippet = row.snippet.strip()
        if not snippet and row.body.strip():
            compact = " ".join(row.body.split())
            snippet = compact[:240] + ("…" if len(compact) > 240 else "")
        return MailMessageRow(
            row.message_id,
            row.sender,
            row.subject,
            row.date,
            row.read,
            snippet,
            body="",
        )

    def list_recent(
        self, *, limit: int, mailbox: str, since_hours: int
    ) -> MailListResult:
        del mailbox, since_hours
        rows = tuple(_row_with_snippet(r) for r in self._messages())
        trimmed = rows[: max(1, limit)]
        return MailListResult(
            tuple(self._list_header_row(r) for r in trimmed), "granted"
        )

    def read_message(self, *, message_id: str) -> MailListResult:
        for row in self._messages():
            if row.message_id == message_id:
                return MailListResult((row,), "granted")
        return MailListResult((), "granted")

    def search(
        self,
        *,
        sender: str,
        subject: str,
        query: str,
        since_hours: int,
        limit: int,
    ) -> MailListResult:
        del since_hours
        hits: list[MailMessageRow] = []
        sender_l = sender.lower()
        subject_l = subject.lower()
        query_l = query.lower()
        for row in self._messages():
            hay_sender = row.sender.lower()
            hay_subject = row.subject.lower()
            if sender_l and sender_l not in hay_sender:
                continue
            if subject_l and subject_l not in hay_subject:
                continue
            if query_l and query_l not in hay_sender and query_l not in hay_subject:
                continue
            hits.append(self._list_header_row(row))
            if len(hits) >= max(1, limit):
                break
        return MailListResult(tuple(hits), "granted")

    def save_draft(
        self, *, message_id: str, draft_id: str | None, body: str
    ) -> dict[str, Any]:
        known_ids = {r.message_id for r in self._messages() if r.message_id}
        if message_id not in known_ids:
            return {"error": "message_not_found"}
        outbox = _read_outbox(self._outbox_path)
        drafts: dict[str, Any] = outbox["drafts"]
        if draft_id is not None and draft_id not in drafts:
            return {"error": "draft_gone"}
        if draft_id is None:
            # One draft per thread in the outbox JSON.
            for key, entry in drafts.items():
                if isinstance(entry, dict) and entry.get("message_id") == message_id:
                    drafts[key] = {"message_id": message_id, "body": body}
                    _write_outbox(self._outbox_path, outbox)
                    return {"draft_id": key}
            draft_id = self._new_draft_id(drafts)
            drafts[draft_id] = {"message_id": message_id, "body": body}
        else:
            drafts[draft_id] = {"message_id": message_id, "body": body}
        _write_outbox(self._outbox_path, outbox)
        return {"draft_id": draft_id}

    @staticmethod
    def _new_draft_id(drafts: dict[str, Any]) -> str:
        n = len(drafts) + 1
        while f"draft-{n}" in drafts:
            n += 1
        return f"draft-{n}"


_SEND_LIKE = re.compile(r"(send|transmit|deliver|outgoing)", re.IGNORECASE)


def fixture_backend_has_no_send_surface(backend: object) -> bool:
    for name in dir(backend):
        if name.startswith("_"):
            continue
        if _SEND_LIKE.search(name):
            return False
    return True
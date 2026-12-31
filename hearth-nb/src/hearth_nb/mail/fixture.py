"""Synthetic Mail.app mailbox for test lanes (HEA-299). Read + draft save only."""

from __future__ import annotations

import json
import os
import pwd
import re
import stat
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from hearth_nb.mail.runtime import (
    MailListResult,
    MailMessageRow,
    _row_with_snippet,
    _truncate_body,
    fixture_reply_headers,
    fixture_reply_matches,
    row_in_mailbox,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]

_TRUTHY = frozenset({"1", "true", "yes", "on"})

_FIXTURE_ENV = "HEARTH_NB_MAIL_FIXTURE"
_TEST_DAEMON_ENV = "HEARTH_NB_TEST_DAEMON"


def mail_fixture_path_configured() -> bool:
    return bool((os.environ.get(_FIXTURE_ENV) or "").strip())


def test_lane_marker_active() -> bool:
    val = (os.environ.get(_TEST_DAEMON_ENV) or "").strip().lower()
    return val in _TRUTHY


def mail_fixture_active() -> bool:
    return mail_fixture_path_configured() and test_lane_marker_active()


def fixture_without_lane_message() -> str:
    return (
        f"{_FIXTURE_ENV} is set but this process is not on a test lane. "
        f"Run under the test daemon ({_TEST_DAEMON_ENV}) before pointing at a "
        "fixture mailbox. Refusing to start."
    )


def prod_hearth_app_support_dir() -> Path:
    dirs = prod_hearth_app_support_dirs()
    return dirs[0]


def prod_hearth_app_support_dirs() -> tuple[Path, ...]:
    """Canonical macOS Application Support Hearth dir from every home resolution."""
    homes: list[Path] = [Path.home()]
    try:
        homes.append(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except (KeyError, OSError):
        pass
    out: list[Path] = []
    seen: set[str] = set()
    for home in homes:
        candidate = home / "Library" / "Application Support" / "Hearth"
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        key = _path_key_insensitive(resolved)
        if key in seen:
            continue
        seen.add(key)
        out.append(resolved)
    return tuple(out)


def _path_key_insensitive(path: Path) -> str:
    return str(path).replace("\\", "/").lower()


def _existing_path_chain(path: Path) -> tuple[Path, ...]:
    chain: list[Path] = []
    current = path
    while True:
        if current.exists():
            chain.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    return tuple(chain)


def _path_under_prod_case_insensitive(resolved: Path, prod: Path) -> bool:
    res_key = _path_key_insensitive(resolved)
    prod_key = _path_key_insensitive(prod)
    if res_key == prod_key:
        return True
    prefix = prod_key.rstrip("/") + "/"
    return res_key.startswith(prefix)


def _samefile_as_prod(link: Path, prod: Path) -> bool:
    if not link.exists() or not prod.exists():
        return False
    try:
        if os.path.samefile(link, prod):
            return True
    except OSError:
        return False
    return False


def _fixture_data_dir_hits_prod(resolved: Path, prod: Path) -> bool:
    if _path_under_prod_case_insensitive(resolved, prod):
        return True
    for existing in _existing_path_chain(resolved):
        if _samefile_as_prod(existing, prod):
            return True
    return False


def assert_fixture_data_dir_not_prod(data_dir: Path) -> None:
    if not mail_fixture_path_configured():
        return
    try:
        resolved = Path(data_dir).expanduser().resolve()
    except OSError as exc:
        raise ValueError(
            f"cannot resolve HEARTH_DATA_DIR for fixture mail: {data_dir}"
        ) from exc
    for prod in prod_hearth_app_support_dirs():
        if _fixture_data_dir_hits_prod(resolved, prod):
            raise ValueError(
                "HEARTH_NB_MAIL_FIXTURE cannot use production Application Support "
                f"Hearth data ({prod}); set HEARTH_DATA_DIR to a per-lane test path."
            )


def validate_mail_fixture_env(*, data_dir: Path | None = None) -> None:
    """Refuse startup when fixture mail is misconfigured."""
    if not mail_fixture_path_configured():
        return
    if not test_lane_marker_active():
        raise ValueError(fixture_without_lane_message())
    if data_dir is not None:
        assert_fixture_data_dir_not_prod(data_dir)


def resolve_mail_fixture_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (_REPO_ROOT / path).resolve()
    return path


def _load_mailbox(path: Path) -> tuple[MailMessageRow, ...]:
    try:
        return _parse_mailbox(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read mailbox fixture {path}: {exc}") from exc


def _parse_mailbox(text: str) -> tuple[MailMessageRow, ...]:
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("mailbox fixture must be a JSON list")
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
                mailbox=str(item.get("mailbox") or ""),
            )
        )
    return tuple(rows)


def fixture_outbox_path(data_dir: Path) -> Path:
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
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2))
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class FixtureMailBackend:
    """In-memory mailbox fixture + JSON draft outbox (no transmit path)."""

    def __init__(self, *, mailbox_path: Path, data_dir: Path) -> None:
        assert_fixture_data_dir_not_prod(data_dir)
        self._mailbox_path = mailbox_path
        self._outbox_path = fixture_outbox_path(data_dir)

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
        del since_hours
        rows = tuple(_row_with_snippet(r) for r in self._messages() if row_in_mailbox(r, mailbox))
        trimmed = rows[: max(1, limit)]
        return MailListResult(
            tuple(self._list_header_row(r) for r in trimmed), "granted"
        )

    def read_message(self, *, message_id: str) -> MailListResult:
        for row in self._messages():
            if row.message_id == message_id:
                body = _truncate_body(row.body)
                return MailListResult(
                    (
                        MailMessageRow(
                            row.message_id,
                            row.sender,
                            row.subject,
                            row.date,
                            row.read,
                            row.snippet,
                            body,
                        ),
                    ),
                    "granted",
                )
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

    def read_draft(self, draft_id: str) -> dict[str, Any]:
        draft = _read_outbox(self._outbox_path)["drafts"].get(draft_id)
        return draft if isinstance(draft, dict) else {}

    def order_draft_candidates(self, *, limit: int) -> tuple[MailMessageRow, ...]:
        return self._messages()[:limit]

    def save_draft(
        self, *, message_id: str, draft_id: str | None, body: str, expected_reply: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        row = next((r for r in self._messages() if r.message_id == message_id), None)
        if row is None:
            return {"error": "message_not_found"}
        outbox = _read_outbox(self._outbox_path)
        drafts: dict[str, Any] = outbox["drafts"]
        if draft_id is not None and draft_id not in drafts:
            return {"error": "draft_gone"}
        if draft_id is None:
            headers = fixture_reply_headers(row)
            if expected_reply is not None and not fixture_reply_matches(row, headers, expected_reply):
                return {"error": "recipient_mismatch"}
            draft_id = uuid4().hex
            drafts[draft_id] = {"message_id": message_id, **headers}
        drafts[draft_id]["body"] = body
        _write_outbox(self._outbox_path, outbox)
        return {"draft_id": draft_id}

    def save_new_draft(self, *, to: list[str], subject: str, body: str) -> dict[str, Any]:
        outbox = _read_outbox(self._outbox_path)
        draft_id = uuid4().hex
        outbox["drafts"][draft_id] = {"to": to, "subject": subject, "body": body}
        _write_outbox(self._outbox_path, outbox)
        return {"draft_id": draft_id}


_SEND_LIKE = re.compile(r"(send|transmit|deliver|outgoing)", re.IGNORECASE)


def fixture_backend_has_no_send_surface(backend: object) -> bool:
    for name in dir(backend):
        if name.startswith("_"):
            continue
        if _SEND_LIKE.search(name):
            return False
    return True


def _test_copy_inbox_reply(bundled_mailbox: Path) -> str:
    """Read from the test launcher's verified working directory."""
    try:
        expected = bundled_mailbox.read_bytes()
        directory = os.open("synthetic-mail", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("mailbox.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as mailbox:
                info = os.fstat(mailbox.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("mailbox must be a regular file in the container")
                # Refuse substituted data before parsing or rendering it.
                data = mailbox.read(len(expected) + 1)
                if data != expected:
                    raise ValueError("mailbox differs from the signed resource")
        finally:
            os.close(directory)
        inbox = [row for row in _parse_mailbox(data.decode("utf-8")) if row_in_mailbox(row, "INBOX")]
        inbox.sort(key=lambda row: datetime.fromisoformat(row.date), reverse=True)
    except (OSError, TypeError, ValueError):
        return "Mail is not connected"

    if not inbox:
        return "The sample inbox is empty."
    lines = [f"• {row.sender} — {row.subject}" for row in inbox[:5]]
    return "\n".join(("Recent sample inbox messages:", *lines))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "recent-inbox":
        raise SystemExit("usage: python -m hearth_nb.mail.fixture recent-inbox BUNDLED_MAILBOX")
    print(_test_copy_inbox_reply(Path(sys.argv[2])))

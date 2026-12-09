"""Persist versioned drafts and deliver each Telegram request at most once."""

import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from weakref import WeakValueDictionary

from hearth_nb.documents.draft import DocumentArgs, draft_document
from hearth_nb.documents.render import create_document
from hearth_nb.documents.send_file import send_file
from hearth_nb.secret_redaction import redact_credentials

_LOCKS: WeakValueDictionary = WeakValueDictionary()
_FAILED_DELIVERY = "I saved the document locally, but couldn’t confirm delivery in Telegram."


def _key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _save(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(data)
            temp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


async def deliver_draft(settings, channel, message, user_id: str, integrity) -> str | None:
    meta = message.metadata or {}
    chat = str(message.chat_id)
    scope = _key(str(settings.data_dir), chat, user_id, meta.get("message_thread_id"))
    text = redact_credentials(message.content)
    source = redact_credentials(meta.get("reply_target_text") or "")
    fingerprint = _key(text.strip(), source)
    request_id = _key(scope, meta.get("message_id") or fingerprint)
    root = Path.home() / "Hearth" / "Documents"
    lock = _LOCKS.setdefault((root, scope), asyncio.Lock())
    async with lock:
        try:
            return await _deliver(settings, channel, chat, scope, request_id,
                                  fingerprint, root, text, source, integrity, meta.get("message_thread_id"))
        except UnicodeEncodeError:
            return "I couldn’t render those characters in PDF. Try Word or Markdown."
        except Exception:
            # Model and transport errors can include private text or credentials.
            return "I couldn’t prepare the document. Please try again."


async def _deliver(settings, channel, chat, scope, request_id, fingerprint, root,
                   text, source, integrity, thread_id) -> str | None:
    state = root / ".hearth"
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(state / "drafts.sqlite3")) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS drafts (
            request_id TEXT PRIMARY KEY, scope TEXT, fingerprint TEXT, payload TEXT,
            version INTEGER, family TEXT, sent INTEGER DEFAULT 0)""")
        previous = db.execute("SELECT sent FROM drafts WHERE request_id = ?", (request_id,)).fetchone()
        if previous:
            return "" if previous[0] else _FAILED_DELIVERY
        latest = db.execute(
            "SELECT payload, version, family, fingerprint, sent, request_id FROM drafts "
            "WHERE scope = ? ORDER BY rowid DESC LIMIT 1", (scope,)
        ).fetchone()
        if latest and latest[3] == fingerprint:
            return "" if latest[4] else _FAILED_DELIVERY
        decision = await draft_document(settings, {
            "request": text[:16000], "quoted_source": source[:12000],
            "last_document": json.loads(latest[0]) if latest else None,
        })
        if decision.action == "none" and decision.document is None:
            return None
        if decision.action in {"revise", "append"} and not latest:
            return "I don’t have a previous document to revise in this chat."
        if decision.action not in {"create", "revise", "append"} or decision.document is None:
            return "I couldn’t prepare the document. Please try again."
        args = decision.document
        version, family = 1, request_id
        if decision.action in {"revise", "append"}:
            prior = DocumentArgs.model_validate_json(latest[0])
            content = args.content_markdown
            if decision.action == "append":
                content = prior.content_markdown + "\n\n" + content
            args = DocumentArgs(title=prior.title, format=prior.format, content_markdown=content)
            version, family = latest[1] + 1, latest[2]
        args = DocumentArgs.model_validate({
            key: redact_credentials(value) for key, value in args.model_dump().items()
        })
        slug = re.sub(r"[^\w-]+", "-", args.title).strip("-_")[:48] or "Document"
        folder = root / family[:24]
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / f"{slug}-v{version}.{args.format}"
        rendered = create_document(**args.model_dump())
        with db:
            # Claim the request before upload. An interrupted upload may already have landed.
            added = db.execute(
                "INSERT OR IGNORE INTO drafts SELECT ?, ?, ?, ?, ?, ?, 0 WHERE ? IS "
                "(SELECT request_id FROM drafts WHERE scope = ? ORDER BY rowid DESC LIMIT 1)",
                (request_id, scope, fingerprint, args.model_dump_json(), version, family,
                 latest[5] if latest else None, scope),
            )
            if not added.rowcount:
                if db.execute("SELECT 1 FROM drafts WHERE request_id = ?", (request_id,)).fetchone():
                    return ""
                return "The last document changed while I was drafting. Please try again."
            _save(path, rendered)
        integrity.finalized = True
        try:
            await send_file(channel._require_app().bot, chat, path,
                            caption=f"Document ready (v{version}).", thread_id=thread_id)
        except Exception:
            return _FAILED_DELIVERY
        with db:
            db.execute("UPDATE drafts SET sent = 1 WHERE request_id = ?", (request_id,))
        return ""

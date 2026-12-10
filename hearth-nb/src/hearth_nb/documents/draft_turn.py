"""Persist versioned drafts and deliver each Telegram request at most once."""

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from uuid import uuid4
from weakref import WeakValueDictionary

from hearth_nb.documents.draft import (
    DocumentArgs,
    draft_document,
    might_be_document_request,
    prompt_fits_context,
)
from hearth_nb.documents.render import PdfTextEncodingError, create_document
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.documents.send_file import send_file
from hearth_nb.secret_redaction import redact_credentials

logger = logging.getLogger(__name__)
_LOCKS: WeakValueDictionary = WeakValueDictionary()
_FAILED_DELIVERY = "I saved the document locally, but couldn’t confirm delivery in Telegram."
_FAILED_DRAFT = "I couldn’t prepare the document. Please try again."
_MISSING_DRAFT = "I couldn’t find the saved document. Please send a new request."
_PDF_FALLBACK = "The PDF font can’t display some characters in this draft. I saved it as Markdown."
_TOO_LONG = (
    "That’s too long for my local model to handle without cutting text off, so I didn’t "
    "change anything. Try a shorter request or quote, or ask for a new, shorter document."
)


def _key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _save(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    # Persist the rename and directories from the draft family up through the home directory.
    for directory in path.parents[:4]:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _draft_path(root: Path, args: DocumentArgs, family: str, version: int) -> Path:
    slug = re.sub(r"[^\w-]+", "-", args.title).strip("-_")[:48] or "Document"
    return root / family[:24] / f"{slug}-v{version}.{args.format}"


def _same(reply: str) -> tuple[str, str]:
    return reply, reply


async def deliver_draft(settings, channel, message, user_id: str, integrity) -> str | None:
    """Reply text ("" when nothing more to send), or None to continue as normal chat."""
    # Until the model says this is a document request, a failure must not swallow the chat.
    turn = SimpleNamespace(identified=False)
    try:
        meta = message.metadata or {}
        chat = str(message.chat_id)
        scope = _key(str(settings.data_dir), chat, user_id, meta.get("message_thread_id"))
        text = redact_credentials(message.content)
        source = redact_credentials(meta.get("reply_target_text") or "")
        message_id = meta.get("message_id")
        request_id = uuid4().hex if message_id is None else _key(scope, message_id)
        root = Path.home() / "Hearth" / "Documents"
        async with _LOCKS.setdefault((root, scope), asyncio.Lock()):
            outcome = await _deliver(settings, channel, chat, scope, request_id, root,
                                     text, source, integrity, meta.get("message_thread_id"), turn)
    except Exception as exc:
        # Model and transport errors can include private text or credentials.
        logger.warning("document draft failed identified=%s reason=%s",
                       turn.identified, type(exc).__name__)
        if not turn.identified:
            return None
        outcome = _same(_FAILED_DRAFT)
    if outcome is None:
        return None
    reply, note = outcome
    if note:
        _record_turn(settings, chat, text, note)
    return reply


def _record_turn(settings, chat: str, text: str, reply: str) -> None:
    """Thread history and tracing for a turn that never entered ``chat``."""
    from hearth_nb import tracing
    from hearth_nb.app import remember_channel_turn

    try:
        with tracing.turn_trace(settings, source="hearth-nb", channel="telegram",
                                chat_id=chat, user_message=text) as traced:
            traced.intent = "create_document"
            traced.final_reply = reply
        remember_channel_turn(settings, chat, text, reply)
    except Exception as exc:
        logger.warning("document turn not recorded reason=%s", type(exc).__name__)


def _excerpt(settings, request: dict) -> dict:
    """Enough of an oversized request to tell whether it asks for a document."""
    text, last = request["request"], request["last_document"]
    edge = settings.ollama_num_ctx // 8
    if len(text) > 2 * edge:
        text = f"{text[:edge]}\n…\n{text[-edge:]}"
    return {
        "request": text, "quoted_source": "",
        "last_document": last and {**last, "content_markdown": "[omitted]"},
    }


async def _deliver(settings, channel, chat, scope, request_id, root,
                   text, source, integrity, thread_id, turn) -> tuple[str, str | None] | None:
    """(reply, history note). A redelivered update has no note: it is already recorded."""
    state = root / ".hearth"
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(state / "drafts.sqlite3")) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS drafts (
            request_id TEXT PRIMARY KEY, scope TEXT, payload TEXT,
            version INTEGER, family TEXT, sent INTEGER DEFAULT 0)""")
        previous = db.execute(
            "SELECT sent, payload, family, version FROM drafts WHERE request_id = ?", (request_id,)
        ).fetchone()
        if previous:
            sent, payload, family, version = previous
            if sent:
                return "", None
            path = _draft_path(root, DocumentArgs.model_validate_json(payload), family, version)
            return (_FAILED_DELIVERY if path.is_file() else _MISSING_DRAFT), None
        latest = db.execute(
            "SELECT payload, version, family, request_id FROM drafts "
            "WHERE scope = ? ORDER BY rowid DESC LIMIT 1", (scope,)
        ).fetchone()
        request = {
            "request": sanitize_document_text(text),
            "quoted_source": sanitize_document_text(source),
            "last_document": json.loads(latest[0]) if latest else None,
        }
        if not might_be_document_request(text, has_last_document=bool(latest)):
            return None
        fits = prompt_fits_context(settings, request)
        # Oversized input is classified from an excerpt; that answer's document is never saved.
        decision = await draft_document(settings, request if fits else _excerpt(settings, request))
        if decision.action == "none":
            return None
        turn.identified = True
        if not fits:
            # A new document does not need the previous one, which may be what overflowed.
            request["last_document"] = None
            if decision.action != "create" or not prompt_fits_context(settings, request):
                return _same(_TOO_LONG)
            decision = await draft_document(settings, request)
            if decision.action != "create":
                return _same(_FAILED_DRAFT)
        if decision.action in {"revise", "append"} and not latest:
            return _same("I don’t have a previous document to revise in this chat.")
        if decision.document is None:
            return _same(_FAILED_DRAFT)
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
        pdf_fallback = False
        try:
            rendered = create_document(**args.model_dump())
        except PdfTextEncodingError:
            args = args.model_copy(update={"format": "md"})
            rendered = create_document(**args.model_dump())
            pdf_fallback = True
        path = _draft_path(root, args, family, version)
        with db:
            # Serialize the version check, file write and claim across processes.
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM drafts WHERE request_id = ?", (request_id,)).fetchone():
                return "", None
            current = db.execute(
                "SELECT request_id FROM drafts WHERE scope = ? ORDER BY rowid DESC LIMIT 1", (scope,)
            ).fetchone()
            if (current[0] if current else None) != (latest[3] if latest else None):
                return _same("The last document changed while I was drafting. Please try again.")
            path.parent.mkdir(mode=0o700, exist_ok=True)
            _save(path, rendered)
            # Claim before upload. An interrupted upload may already have landed.
            db.execute(
                "INSERT INTO drafts (request_id, scope, payload, version, family) VALUES (?, ?, ?, ?, ?)",
                (request_id, scope, args.model_dump_json(), version, family),
            )
        caption = f"Created {path.name}."
        if pdf_fallback:
            caption = f"{caption} {_PDF_FALLBACK}"
        integrity.finalized = True
        try:
            await send_file(channel._require_app().bot, chat, path,
                            caption=caption, thread_id=thread_id)
        except Exception:
            return _same(_FAILED_DELIVERY)
        with db:
            db.execute("UPDATE drafts SET sent = 1 WHERE request_id = ?", (request_id,))
        return "", f"I sent the document (v{version}, {args.format}) as an attachment."

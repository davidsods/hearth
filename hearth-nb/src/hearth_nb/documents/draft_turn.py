"""Persist versioned drafts and deliver each Telegram request at most once."""

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from typing import Awaitable, Callable
from uuid import uuid4
from weakref import WeakValueDictionary

from nanobot.bus.events import OutboundMessage

from hearth_nb.document_memory import prune_draft_uploads
from hearth_nb.documents.draft import (
    DocumentArgs,
    SourceDocumentArgs,
    draft_document,
    might_be_document_request,
    prompt_fits_context,
    source_drafting_enabled,
)
from hearth_nb.documents.draft_source import named_source_request, resolve_named_source
from hearth_nb.documents.limits import COULD_NOT_READ
from hearth_nb.documents.render import PdfTextEncodingError, _blocks, create_document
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


WORD_SAVE_FLAG = "HEARTH_NB_SAVE_WORD_DOCUMENT_ENABLED"
_WORD_REQUEST = re.compile(
    r"(?:please\s+)?(?:create|write|draft|make|prepare)\s+(?:me\s+)?"
    r"(?:(?:a|an|the)\s+)?(?:word\s+(?:document|file|doc)|docx)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PendingWordSave:
    document: DocumentArgs
    path: Path
    preview_id: int


def _available_word_path(folder: Path, title: str) -> Path:
    stem = re.sub(r"[^\w-]+", "-", title).strip("-_")[:48] or "Document"
    path = folder / f"{stem}.docx"
    version = 2
    while os.path.lexists(path):
        path = folder / f"{stem}-{version}.docx"
        version += 1
    return path


def _publish_word(document: DocumentArgs, path: Path) -> None:
    rendered = create_document(**document.model_dump(), formatted_docx=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".hearth-word-", delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(rendered)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            # Link fails atomically if the destination is any kind of existing entry.
            os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


async def word_save_turn(
    settings, pending: dict[str, PendingWordSave], sender: str, text: str,
    reply_id: int | None, *, other_approval: bool, send: Callable[[str], Awaitable[int]],
) -> bool:
    """Handle a verified Telegram turn. Only a delivered preview can arm a save."""
    previous = pending.get(sender)
    answer = text.strip().casefold()
    if previous and answer in {"yes", "no"}:
        if reply_id != previous.preview_id:
            if other_approval:
                return False
            await send("Please reply directly to the Word document preview with Yes or No.")
            return True
        del pending[sender]
        if answer == "no":
            await send("Word document save canceled.")
            return True
        document = previous.document
        folder = previous.path.parent
        try:
            _publish_word(document, previous.path)
        except FileExistsError:
            notice = "That filename is already taken. Confirm this new path to save.\n\n"
        except Exception as exc:
            logger.warning("Word document publish failed reason=%s", type(exc).__name__)
            await send("I couldn’t save the Word document in Documents. Please try a new request.")
            return True
        else:
            await send(f"Saved the Word document to {previous.path}.")
            return True
    elif reply_id is None and not other_approval and _WORD_REQUEST.match(text):
        pending.pop(sender, None)
        folder = Path.home().resolve() / "Documents"
        if not folder.is_dir():
            await send(f"I couldn’t find the Documents folder at {folder}.")
            return True
        request = {
            "request": (
                "Draft a new Word document from the request below. Use only its supplied material. "
                "Preserve every supplied section heading, bullet and table row. "
                "Use Markdown for headings, bullets and pipe tables. Use <br> for each line break "
                "in content_markdown. Put the document title in the title field only.\n\n"
                + sanitize_document_text(redact_credentials(text))
            ),
            "quoted_source": "",
            "last_document": None,
        }
        if not prompt_fits_context(settings, request):
            await send(_TOO_LONG)
            return True
        try:
            decision = await draft_document(settings, request)
            if decision.action != "create" or decision.document is None:
                await send("Please include the text for the new Word document in your request.")
                return True
            title = " ".join(redact_credentials(decision.document.title).split())
            markdown = re.sub(
                r"<br\s*/?>", "\n", redact_credentials(decision.document.content_markdown), flags=re.I,
            )
            first, _, body = markdown.lstrip().partition("\n")
            # The formatted renderer supplies the title separately.
            if first.casefold() == f"# {title.casefold()}":
                markdown = body
            document = DocumentArgs(title=title, format="docx", content_markdown=markdown)
        except Exception as exc:
            logger.warning("Word document draft failed reason=%s", type(exc).__name__)
            await send(_FAILED_DRAFT)
            return True
        notice = ""
    else:
        return False

    path = _available_word_path(folder, document.title)
    headings = [body for marker, body in _blocks(document.content_markdown) if marker.startswith("#")]
    summary = "\n".join(f"• {heading}" for heading in headings) or "None"
    preview = (
        f"{notice}Word document: {document.title}\n\nSection headings:\n{summary}\n\n"
        f"Save to {path}\n\nReply directly to this preview with Yes to save or No to cancel."
    )
    if len(preview.encode("utf-16-le")) // 2 > 4096:
        await send("The Word preview is too long for Telegram. Please ask for fewer or shorter headings.")
        return True
    preview_id = await send(preview)
    if type(preview_id) is int and preview_id > 0:
        pending[sender] = PendingWordSave(document, path, preview_id)
    return True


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
    turn = SimpleNamespace(identified=False, source_backed=False)
    try:
        prune_draft_uploads()
        meta = message.metadata or {}
        chat = str(message.chat_id)
        scope = _key(str(settings.data_dir), chat, user_id, meta.get("message_thread_id"))
        text = redact_credentials(message.content)
        source = redact_credentials(meta.get("reply_target_text") or "")
        message_id = meta.get("message_id")
        thread_id = meta.get("message_thread_id")
        request_id = uuid4().hex if message_id is None else _key(scope, message_id)
        root = Path.home() / "Hearth" / "Documents"
        async with _LOCKS.setdefault((root, scope), asyncio.Lock()):
            outcome = await _deliver(settings, channel, chat, scope, request_id, root,
                                     text, source, integrity, thread_id, turn)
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
    if reply and turn.source_backed and thread_id is not None:
        await channel.send(OutboundMessage(channel="telegram", chat_id=chat, content=reply,
                                           metadata={"message_thread_id": thread_id, "message_id": message_id}))
        return ""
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
            if sent or json.loads(payload)["format"] == "text":
                return "", None
            path = _draft_path(root, DocumentArgs.model_validate_json(payload), family, version)
            return (_FAILED_DELIVERY if path.is_file() else _MISSING_DRAFT), None
        latest_sql = ("SELECT payload, version, family, request_id FROM drafts WHERE scope = ? "
                      "AND (? OR json_extract(payload, '$.format') != 'text') ORDER BY rowid DESC LIMIT 1")
        visible = (scope, source_drafting_enabled())
        latest = db.execute(latest_sql, visible).fetchone()
        last_document = json.loads(latest[0]) if latest else None
        request = {
            "request": sanitize_document_text(text),
            "quoted_source": sanitize_document_text(source),
            "last_document": last_document,
        }
        named = named_source_request(text)
        turn.source_backed = bool(named or (last_document and last_document["format"] == "text"))
        if not named and not might_be_document_request(text, has_last_document=bool(latest)):
            return None
        if named:
            turn.identified = True
            source_result = await resolve_named_source(settings, chat, named, root)
            if source_result.reply:
                return _same(redact_credentials(source_result.reply))
            reference = sanitize_document_text(redact_credentials(source_result.text))
            if not reference:
                return _same(COULD_NOT_READ)
            request.update(quoted_source=reference, last_document=None, named_source_format=named.format)
        fits = prompt_fits_context(settings, request)
        if named and not fits:
            return _same(_TOO_LONG)
        # Oversized input is classified from an excerpt; that answer's document is never saved.
        decision = await draft_document(settings, request if fits else _excerpt(settings, request))
        if named and decision.action != "create":
            return _same(_FAILED_DRAFT)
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
        if named:
            args = args.model_copy(update={"format": named.format})
        elif decision.action in {"revise", "append"}:
            prior = SourceDocumentArgs.model_validate_json(latest[0])
            content = args.content_markdown
            if decision.action == "append":
                content = prior.content_markdown + "\n\n" + content
            args = SourceDocumentArgs(title=prior.title, format=prior.format, content_markdown=content)
            version, family = latest[1] + 1, latest[2]
        args = SourceDocumentArgs.model_validate({
            key: redact_credentials(value) for key, value in args.model_dump().items()
        })
        if args.format == "text" and not named and decision.action == "create":
            return _same(_FAILED_DRAFT)
        pdf_fallback = False
        try:
            rendered = None if args.format == "text" else create_document(**args.model_dump())
        except PdfTextEncodingError:
            args = args.model_copy(update={"format": "md"})
            rendered = create_document(**args.model_dump())
            pdf_fallback = True
        path = _draft_path(root, args, family, version) if rendered is not None else None
        with db:
            # Serialize the version check, file write and claim across processes.
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM drafts WHERE request_id = ?", (request_id,)).fetchone():
                return "", None
            current = db.execute(latest_sql, visible).fetchone()
            if (current and current[3]) != (latest and latest[3]):
                return _same("The last document changed while I was drafting. Please try again.")
            if path is not None:
                path.parent.mkdir(mode=0o700, exist_ok=True)
                _save(path, rendered)
            # Claim before upload. An interrupted upload may already have landed.
            db.execute(
                "INSERT INTO drafts (request_id, scope, payload, version, family) VALUES (?, ?, ?, ?, ?)",
                (request_id, scope, args.model_dump_json(), version, family),
            )
        if path is None:
            integrity.finalized = True
            return args.content_markdown, f"I drafted the text in chat (v{version})."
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

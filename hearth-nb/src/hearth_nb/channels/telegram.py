"""Telegram on nanobot's channel, with Hearth's turn pipeline behind the bus.

The bot token is read at runtime from the nb-test vault or ``~/.hearth/test-bot.env``
and kept on the in-memory ``TelegramConfig`` only. This module never writes
``~/.nanobot`` (nanobot's home is the hearth data dir) and never starts nanobot pairing
or the WebUI connect flow.

Allow rules match ``hearth_daemon.config.Settings.telegram_chat_allowed``:
a non-empty ``HEARTH_TELEGRAM_ALLOWED_CHAT_IDS`` is the only accept list;
an empty list denies every chat unless ``HEARTH_TELEGRAM_ALLOW_UNRESTRICTED``
is true. Denied chats are dropped with no reply.

Run explicitly (not from the menu-bar app)::

    HEARTH_OLLAMA_BASE_URL=http://127.0.0.1:11434/v1 \\
    HEARTH_DATA_DIR=$HOME/.hearth/nb-test \\
    HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=<chat id> \\
    python -m hearth_nb telegram
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import logging
import os
import re
import shutil
import signal
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
from nanobot.bus.delivery import DeliveryRejectedError
from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.bus.delivery import ChannelNotReadyError
from nanobot.bus.queue import MessageBus
from nanobot.channels.telegram import runtime as telegram_runtime
from nanobot.channels.telegram.runtime import TelegramChannel, TelegramConfig
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageEntity, Update
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import ApplicationHandlerStop, CommandHandler, ContextTypes, MessageHandler, Updater, filters

from hearth_nb.app import (
    HearthSettings,
    bootstrap_hearth_nb,
    chat,
    load_settings,
    remember_channel_turn,
)
from hearth_nb.briefing.runtime import get_briefing_service, send_telegram_briefing, stop_briefing_cron
from hearth_nb.reminders.runtime import ensure_reminder_delivery, stop_reminder_cron
from hearth_nb.approvals import (
    ApprovalGate, ApprovalReshow, PendingAction, SendApprovalReshow,
    _APPROVAL_CHANGED_MESSAGE, _BrowserCallbackRefusal, _FORGED_MESSAGE, _TELEGRAM_CALLBACK_PROOF,
    _TELEGRAM_REPLY_IDS, _TELEGRAM_VOICE_REPLY, approval_seen_at_turn_start,
    capture_approval_requests, pending_approval_owner_user_id,
    resolve_approval_reply,
)
from hearth_nb.approvals_store import APPLE_NOTES_WRITE_ACTION, BROWSER_APPROVAL_TOOLS, CALENDAR_APPROVAL_TOOLS
from hearth_nb.flags import flag_env_value, nb_browser_actions_enabled
from hearth_nb.idle_scheduler import active_scheduler, foreground, prioritize_update, serve as serve_idle_background
from hearth_nb.idle_scheduler.control import control_intent, control_reply
from hearth_nb.channels.telegram_approvals import approval_buttons_for_pending, approval_gate_for
from hearth_nb.channels.telegram_confirm import (
    LEGACY_CALLBACK_ANSWER,
    approval_button_rows,
    build_approval_inline_keyboard,
    nb_confirm_buttons_enabled,
    parse_approval_callback_data,
)
from hearth_nb.channels.telegram_batching import (
    ChatTurnCoordinator,
    _store_adapter_prefetch_eligible,
    bind_memory_reply,
    memory_reply_target,
    strip_untrusted_prefetch_eligibility,
    telegram_prefetch_eligible,
    message_batching_enabled,
    serve_inbound_batched,
)
from hearth_nb.channels.telegram_commands import (
    build_telegram_help_reply,
    build_telegram_start_reply,
)
from hearth_nb.channels.telegram_pairing import CALLBACK_PREFIX, TelegramPairing, pairing_allows, private_user
from hearth_nb.documents.classify import classify_document, fallback_filename, safe_display_name
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.documents.draft import document_creation_enabled
from hearth_nb.documents.draft_turn import WORD_SAVE_FLAG, PendingWordSave, word_save_turn
from hearth_nb.documents.files import make_download_dir, safe_file_key
from hearth_nb.documents.pipeline import deliver_inbound_document_turn, immediate_document_reply
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.documents.types import InboundDocument
from hearth_nb.eval_draft import telegram_badreply_reply
from hearth_nb.memory_learn import (
    LearnedFact, TelegramOfferDraft, guard_memory_reply, memory_learn_enabled, memory_offer_answer, record_telegram_offer,
    resolve_telegram_offer, stage_offer, telegram_offer_draft, telegram_offer_waiting,
)
from hearth_nb.photos.telegram_photo import PhotoCaption
from hearth_nb.preference_turn import complete_memory_offer
from hearth_nb.reminders.runtime import ReminderTurnContext
from hearth_nb.prompts.loader import web_research_enabled_from_env
from hearth_nb.secret_redaction import redact_secrets, register_exact_secret
from hearth_nb.reply_prompt_guard import block_system_prompt_leak_reply
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.test_bot_token import verify_test_bot_token
from hearth_nb.tools.apple_notes_write import PREVIEW_UNAVAILABLE, notes_approval_fits
from hearth_nb.traces_cli import telegram_owner_chat_id, telegram_traces_reply
from hearth_nb.turn.handlers.meeting_prep import (
    CHOICE_DELIVERY_FLAG,
    TelegramMeetingChoiceTurn,
    telegram_meeting_choice_turn,
)
from hearth_nb.why_command import WHY_TURN_LABEL, telegram_why_reply, why_enabled
from hearth_nb.voice import voice_actions_enabled
from hearth_nb.channels.telegram_progress import (
    TelegramTurnProgress,
    bind_telegram_turn_progress,
    nb_telegram_progress_enabled,
    reset_telegram_turn_progress,
)
from hearth_nb import tracing as trace_db

logger = logging.getLogger(__name__)

_NOISY_HTTP_LOGGERS = ("httpx", "httpcore", "telegram", "telegram.ext")


def telegram_chat_allowed(
    chat_id: int,
    *,
    allowed: Sequence[int],
    unrestricted: bool,
) -> bool:
    """Deny-by-default, identical to ``Settings.telegram_chat_allowed``."""
    if allowed:
        return chat_id in allowed
    return unrestricted


def _reply_to_message_id(message: object, chat_id: int) -> int | None:
    """Return 0 for an unknown reply target and None for a message without a reply."""
    if getattr(message, "external_reply", None) is not None:
        return 0
    reply_to = getattr(message, "reply_to_message", None)
    if reply_to is not None:
        if getattr(reply_to, "chat_id", None) == chat_id:
            return getattr(reply_to, "message_id", None) or 0
        return 0
    if any(
        getattr(message, field, None) is not None
        for field in ("quote", "reply_to_story", "reply_to_checklist_task_id")
    ):
        return 0
    return None


# Message fields a prefetch-eligible message may carry. Every other field of the
# pinned python-telegram-bot Message, and any unknown api_kwargs, must be empty.
_PREFETCH_MESSAGE_FIELDS = frozenset(
    {"self", "message_id", "date", "chat", "from_user", "text", "entities", "link_preview_options", "api_kwargs"}
)
_PREFETCH_ENTITY_TYPES = frozenset({MessageEntity.URL, MessageEntity.TEXT_LINK})
_MESSAGE_FIELDS = tuple(inspect.signature(Message.__init__).parameters)


def _message_prefetch_eligible(message: object, user: object, chat_id: int, *, reply: bool = False) -> bool:
    """Allowlist: one plain text message typed by the private chat's own human user."""
    chat = getattr(message, "chat", None)
    if getattr(chat, "type", None) != "private":
        return False
    if user is None or getattr(user, "is_bot", True) is not False or getattr(user, "id", None) != chat_id:
        return False
    from_user = getattr(message, "from_user", None)
    if from_user is not None and getattr(from_user, "id", None) != chat_id:
        return False
    if not str(getattr(message, "text", None) or "").strip():
        return False
    if any(getattr(entity, "type", None) not in _PREFETCH_ENTITY_TYPES for entity in getattr(message, "entities", None) or ()):
        return False
    if getattr(message, "api_kwargs", None):
        return False
    return not any(
        getattr(message, name, None) for name in _MESSAGE_FIELDS
        if name not in _PREFETCH_MESSAGE_FIELDS and not (reply and name in {"reply_to_message", "quote"})
    )


# Telegram gives every anonymous group admin (and every linked-channel post) one shared
# synthetic user id, so such a sender cannot own, cancel or approve an approval (HEA-379).
_UNATTRIBUTABLE_SENDER_IDS = frozenset({"1087968824", "777000"})


def _attributable_user_id(value: object) -> str:
    """The sender id as a string, or "" when it is shared by several real people."""
    user_id = str(value or "")
    return "" if user_id in _UNATTRIBUTABLE_SENDER_IDS else user_id


def _is_forwarded_message(message: object) -> bool:
    legacy_fields = getattr(message, "api_kwargs", None) or {}
    return bool(getattr(message, "is_automatic_forward", False)) or any(
        getattr(message, field, None) is not None or legacy_fields.get(field) is not None
        for field in (
            "forward_origin",
            "forward_from",
            "forward_from_chat",
            "forward_from_message_id",
            "forward_signature",
            "forward_date",
            "forward_sender_name",
        )
    )


def _scrub(text: str, secrets: Sequence[str]) -> str:
    cleaned = text
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "<REDACTED>")
    return redact_secrets(cleaned)


class _SecretLogFilter(logging.Filter):
    """Redact the in-memory bot token and other secret shapes before emit."""

    def __init__(self, secrets: Sequence[str]) -> None:
        super().__init__()
        self._secrets = tuple(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _scrub(record.msg, self._secrets)
        def clean(arg: object) -> object:
            return _scrub(arg, self._secrets) if isinstance(arg, str) else arg

        # logging passes one dict through as is, for "%(name)s" messages.
        if isinstance(record.args, Mapping):
            record.args = {key: clean(value) for key, value in record.args.items()}
        elif record.args:
            record.args = tuple(clean(arg) for arg in record.args)
        if record.exc_info:
            record.exc_text = _scrub(
                logging.Formatter().formatException(record.exc_info),
                self._secrets,
            )
            record.exc_info = None
        elif isinstance(record.exc_text, str):
            record.exc_text = _scrub(record.exc_text, self._secrets)
        return True


def install_log_redaction(token: str) -> None:
    """Install token redaction on the root logger and loguru, if present."""
    if token:
        register_exact_secret(token)
    secrets = (token,) if token else ()
    filt = _SecretLogFilter(secrets)
    root = logging.getLogger()
    if not any(isinstance(item, _SecretLogFilter) for item in root.filters):
        root.addFilter(filt)
    for handler in root.handlers:
        if not any(isinstance(item, _SecretLogFilter) for item in handler.filters):
            handler.addFilter(filt)
    for name in _NOISY_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        from loguru import logger as loguru_logger
    except ImportError:
        return

    def _patch(record: dict) -> None:
        message = record.get("message")
        if isinstance(message, str):
            record["message"] = _scrub(message, secrets)

    loguru_logger.configure(patcher=_patch)


def remember_token_for_traces(settings: HearthSettings, token: str) -> None:
    """Exact-redact ``token`` in traces.db. The value is not logged."""
    if not token:
        return
    trace_db.get_tracing(settings)
    trace_db.register_live_secret_redaction(token)


_LITERAL_SHORTCUT_CONFIRM: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hearth_literal_shortcut_confirm",
    default=False,
)
_TELEGRAM_DELIVERY_GATE: contextvars.ContextVar[ApprovalGate | None] = contextvars.ContextVar(
    "hearth_telegram_delivery_gate",
    default=None,
)
_PREVIEW_APPROVAL_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hearth_preview_approval_id", default="",
)
# HEA-351: the turn's stored prompt and receipts for chunks containing it.
_CALENDAR_CONFIRM_IDS: contextvars.ContextVar[tuple[str, list[int]] | None] = contextvars.ContextVar(
    "hearth_calendar_confirm_ids",
    default=None,
)
# Successful text chunks from one calendar confirmation send.
_CALENDAR_CONFIRM_CHUNKS: contextvars.ContextVar[list[tuple[str, int | None, bool]] | None] = contextvars.ContextVar(
    "hearth_calendar_confirm_chunks",
    default=None,
)
_MEMORY_SUMMARY_IDS = contextvars.ContextVar("hearth_memory_summary_ids", default=None)
_PROACTIVE_DELIVERY = contextvars.ContextVar("hearth_telegram_proactive_delivery", default=False)
_MEETING_CHOICE_IDS: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar(
    "hearth_telegram_meeting_choice_ids", default=None,
)


async def _send_recording_calendar_confirms(
    channel: HearthTelegramChannel,
    msg: OutboundMessage,
    approval_id: str,
    *,
    pending: PendingAction | None = None,
    user_id: str = "",
    reshow: bool = False,
) -> list[int] | None:
    """Return HEA-351 receipts and save any keyboard-free targets for typed replies."""
    gate = _TELEGRAM_DELIVERY_GATE.get()
    if pending is not None and pending.action_id != approval_id:
        pending = None
    confirm_prompt = str(pending.payload.get("confirm_prompt") or "").strip() if pending else ""
    shows_prompt = bool(confirm_prompt and confirm_prompt in msg.content)
    if pending and pending.action_type == APPLE_NOTES_WRITE_ACTION:
        fallback = msg.buttons if msg.buttons and not getattr(getattr(channel, "config", None), "inline_keyboards", True) else None
        fits = not shows_prompt or notes_approval_fits(msg.content, fallback)
        if not fits or not (shows_prompt or pending.payload.get("confirm_delivered_at")):
            if not fits and gate is not None and not pending.payload.get("confirm_delivered_at"):
                if (store := gate._approval_store_for(pending.action_type)) is not None:
                    store.claim_for_deny(pending.action_id, chat_id=msg.chat_id, user_id=user_id)
            await channel.send(replace(msg, content=msg.content if fits else PREVIEW_UNAVAILABLE, buttons=None))
            return None
    stored_prompt = ""
    prompt = ""
    if (
        gate is not None
        and pending is not None
        and pending.action_type in CALENDAR_APPROVAL_TOOLS
        and pending_approval_owner_user_id(pending) == user_id
    ):
        stored_prompt = confirm_prompt
        prompt = msg.content.strip() if reshow else stored_prompt
    chunks: list[tuple[str, int | None, bool]] | None = [] if prompt and prompt in msg.content else None
    chunks_token = _CALENDAR_CONFIRM_CHUNKS.set(chunks)
    receipts: list[int] = []
    receipts_token = _CALENDAR_CONFIRM_IDS.set((stored_prompt, receipts) if stored_prompt else None)
    preview_id = approval_id if pending is not None and (
        shows_prompt or msg.buttons or reshow or isinstance(msg.content, ApprovalReshow)
    ) else ""
    preview_token = _PREVIEW_APPROVAL_ID.set(preview_id)
    try:
        await channel.send(msg)
    finally:
        _PREVIEW_APPROVAL_ID.reset(preview_token)
        _CALENDAR_CONFIRM_CHUNKS.reset(chunks_token)
        _CALENDAR_CONFIRM_IDS.reset(receipts_token)
    if gate is not None and chunks and not any(keyboard for _, _, keyboard in chunks):
        body = msg.content
        if msg.buttons:
            body = f"{body}\n\n{channel._buttons_as_text(msg.buttons)}"
        targets = _calendar_typed_reply_targets(body, prompt, chunks, reshow=reshow)
        if targets:
            try:
                gate.mark_confirm_delivered(
                    approval_id, chat_id=msg.chat_id, user_id=user_id,
                    message_ids=targets, typed_calendar_reply=True,
                )
            except Exception:
                logger.exception("calendar typed reply receipt skipped")
    return receipts


def _calendar_typed_reply_targets(
    body: str, prompt: str, chunks: list[tuple[str, int | None, bool]], *, reshow: bool,
) -> list[int]:
    if len(chunks) < 2 and not reshow:
        return []
    split = telegram_runtime._split_telegram_markdown
    limit = telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN
    texts = [text for text, _, _ in chunks]
    if split(body, limit) != texts:
        return []
    targets: set[int] = set()
    for match in re.finditer(re.escape(prompt), body):
        edges = []
        # Change one character at a time without moving Telegram's split points.
        for offset in (match.start(), match.end() - 1):
            marker = "?" if body[offset] == "!" else "!"
            marked = split(body[:offset] + marker + body[offset + 1:], limit)
            edge = next((i for i, (text, probe) in enumerate(zip(texts, marked)) if text != probe), None)
            if edge is None:
                return []
            edges.append(edge)
        if reshow or edges[0] < edges[1]:
            targets.update(range(edges[0], edges[1] + 1))
    return [
        mid for i, (_, mid, _) in enumerate(chunks)
        if i in targets and type(mid) is int and mid > 0
    ]


def _send_prompt_chunks(content: str, prompt: str) -> tuple[tuple[str, ...], tuple[tuple[str, bool], ...]]:
    if not prompt:
        return (), ()
    closing = prompt.rsplit("\n", 1)[-1]
    marked = list(content)
    marker = "?" if closing.endswith("!") else "!"
    closing_starts: list[int] = []
    start = 0
    while (start := content.find(prompt, start)) >= 0:
        end = start + len(prompt)
        line_start = end - len(closing)
        line_end = content.find("\n", end)
        suffix = content[end:line_end] if line_end >= 0 else content[end:]
        if (line_start == 0 or content[line_start - 1] == "\n") and not suffix.strip():
            marked[end - 1] = marker
            closing_starts.append(line_start)
        start += 1
    if not closing_starts:
        return (), ()

    # Mark valid instruction endings in a scratch copy. Replacing punctuation
    # preserves split points, even when a quoted instruction spans two chunks.
    split = telegram_runtime._split_telegram_markdown
    limit = telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN
    chunks = split(content, limit)
    marked_chunks = split("".join(marked), limit)
    if len(chunks) != len(marked_chunks):
        return (), ()
    closing_pattern = re.compile(re.escape(closing))
    counts = [
        sum(
            marked_chunk[match.end() - 1] == marker for match in closing_pattern.finditer(chunk)
        ) if len(chunk) == len(marked_chunk) else 0
        for chunk, marked_chunk in zip(chunks, marked_chunks)
    ]
    if sum(counts) == len(closing_starts):
        return (), tuple((chunk, bool(count)) for chunk, count in zip(chunks, counts))

    # Split sections independently so an open fence cannot break a verified instruction.
    boundaries = [0, *closing_starts, len(content)]
    sections = tuple(content[start:end] for start, end in zip(boundaries, boundaries[1:]))
    return sections, tuple(
        (chunk, section_index > 0 and chunk_index == 0 and chunk.startswith(closing))
        for section_index, section in enumerate(sections)
        for chunk_index, chunk in enumerate(split(section, limit))
    )


@dataclass
class _SendConfirmDelivery:
    """Find the Telegram chunk(s) that close a send-confirm prompt.

    The closing line is the prompt's last line (its "Reply yes / Tap Do it"
    instruction). Only the occurrences of that line that end an exact copy of
    the stored prompt are approvable; other occurrences (e.g. the send handler's
    own preview) are not. Chunks are counted in send order, so ``seen`` tracks
    progress through the prompt.
    """

    approval_id: str
    user_id: str | None
    closing: str | None
    buttons: list[list[str]]
    prompt_ends: frozenset[int] = frozenset()
    seen: int = 0
    expected_chunks: tuple[tuple[str, bool], ...] | None = None
    sections: tuple[str, ...] = ()
    send_approval: bool = False

    @classmethod
    def for_content(
        cls, approval_id: str, user_id: str | None, content: str, prompt: str,
        buttons: list[list[str]], *, send_approval: bool,
    ) -> _SendConfirmDelivery:
        if send_approval:
            sections, chunks = _send_prompt_chunks(content, prompt)
            return cls(
                approval_id, user_id, None, buttons, expected_chunks=chunks, sections=sections, send_approval=True,
            )

        # Browser approvals retain their existing prompt matching.
        lines = [line.strip() for line in prompt.splitlines() if line.strip()]
        closing = lines[-1] if lines else None
        # A draft that quotes the closing line makes the line ambiguous.
        if closing is None or prompt.count(closing) != 1 or not prompt.endswith(closing):
            return cls(approval_id, user_id, None, buttons)
        ends: set[int] = set()
        ordinal, start = 0, 0
        while (idx := content.find(closing, start)) >= 0:
            end = idx + len(closing)
            if content[:end].endswith(prompt):
                ends.add(ordinal)
            ordinal, start = ordinal + 1, end
        if not ends:
            return cls(approval_id, user_id, None, buttons)
        return cls(approval_id, user_id, closing, buttons, frozenset(ends))

    def closes_prompt(self, chunk: str) -> bool:
        if self.expected_chunks is not None:
            if self.seen >= len(self.expected_chunks):
                return False
            expected, closes = self.expected_chunks[self.seen]
            if chunk != expected:
                self.expected_chunks = ()
                return False
            self.seen += 1
            return closes
        if self.closing is None:
            return False
        count = chunk.count(self.closing)
        first, self.seen = self.seen, self.seen + count
        return any(i in self.prompt_ends for i in range(first, first + count))


_SEND_CONFIRM_DELIVERY: contextvars.ContextVar[_SendConfirmDelivery | None] = contextvars.ContextVar(
    "hearth_send_confirm_delivery", default=None
)
_BOUND_SHORTCUT_BUTTON = re.compile(r"^(yes|no|y|n):([0-9A-Za-z_-]+)$")


# The bus message published by the current _handle_message call (task-local).
_PUBLISHED_INBOUND: contextvars.ContextVar[InboundMessage | None] = contextvars.ContextVar(
    "telegram_published_inbound", default=None
)


def _mint_text_adapter_prefetch_eligible(inbound: InboundMessage) -> None:
    """HEA-333: the only place a fresh prefetch grant is minted (strict Telegram text handler)."""
    _store_adapter_prefetch_eligible(inbound)


# HEA-349: webhook starts that need edited_message. A single shared wrapper stays
# installed while any such start is in flight, so overlapping starts cannot
# restore each other's wrapper or drop the subscription.
_WEBHOOK_EDIT_CHANNEL: contextvars.ContextVar[object] = contextvars.ContextVar(
    "hearth_webhook_edit_channel", default=None
)
_WEBHOOK_EDIT_GUARD_LOCK = threading.Lock()  # guards wrapper install/refcount only
_WEBHOOK_EDIT_STARTS = 0
_WEBHOOK_EDIT_ORIGINAL: object = None


async def _start_webhook_with_edits(updater: object, *args: object, **kwargs: object) -> object:
    channel = _WEBHOOK_EDIT_CHANNEL.get()
    if channel is not None:
        # Subscription expansion stays gated; the edit guard is always installed.
        if nb_browser_actions_enabled():
            allowed = list(kwargs.get("allowed_updates") or ["message"])
            if "edited_message" not in allowed:
                allowed.append("edited_message")
            kwargs["allowed_updates"] = allowed
        if channel._app is not None:
            channel._app.add_handler(
                MessageHandler(filters.UpdateType.EDITED_MESSAGE, channel._on_edited_message), group=-1
            )
    return await _WEBHOOK_EDIT_ORIGINAL(updater, *args, **kwargs)


def _install_webhook_edit_wrapper() -> None:
    global _WEBHOOK_EDIT_STARTS, _WEBHOOK_EDIT_ORIGINAL
    if _WEBHOOK_EDIT_STARTS == 0:
        _WEBHOOK_EDIT_ORIGINAL = Updater.start_webhook
        Updater.start_webhook = _start_webhook_with_edits  # type: ignore[assignment,method-assign]
    _WEBHOOK_EDIT_STARTS += 1


def _remove_webhook_edit_wrapper() -> None:
    global _WEBHOOK_EDIT_STARTS
    _WEBHOOK_EDIT_STARTS -= 1
    if _WEBHOOK_EDIT_STARTS == 0:
        Updater.start_webhook = _WEBHOOK_EDIT_ORIGINAL  # type: ignore[method-assign]


class HearthTelegramChannel(TelegramChannel):
    """Nanobot Telegram transport with Hearth allow rules and pairing left off."""

    BOT_COMMANDS = [
        BotCommand("start", "Start Hearth"),
        BotCommand("help", "What Hearth can do"),
        BotCommand("badreply", "Review last turn as an eval draft (owner)"),
        BotCommand("traces", "Recent turn traces (owner)"),
    ]

    def __init__(self, config: TelegramConfig, bus: MessageBus, settings: HearthSettings) -> None:
        super().__init__(config, bus)
        self._settings = settings
        self._configured_allowed = tuple(settings.telegram_allowed_chat_ids)
        self._pairing = TelegramPairing(settings.data_dir) if flag_env_value("HEARTH_NB_TELEGRAM_PAIRING") else None
        self._unrestricted = self._pairing is None and bool(settings.telegram_allow_unrestricted)
        self._background_preempted_updates: set[int] = set()
        self._pending_word_saves: dict[str, PendingWordSave] = {}
        self.send_progress = False
        self.send_tool_hints = False
        self.show_reasoning = False

    def __repr__(self) -> str:
        return "HearthTelegramChannel(token=<redacted>, streaming=False)"

    async def _send_memory_offer(self, origin: ReminderTurnContext, fact: LearnedFact) -> None:
        if not memory_learn_enabled() or approval_gate_for(self._settings).has_pending(origin.chat_id):
            return
        offer = fact.offer(telegram=True)
        if guard_memory_reply(offer) != offer:
            return
        try:
            app = await self._wait_for_app()
            if app is None:
                return
            if not pairing_allows(self, origin.chat_id):
                return
            sent = await app.bot.send_message(chat_id=int(origin.chat_id), text=offer)
            delivered_id = getattr(sent, "message_id", None)
            if type(delivered_id) is int and delivered_id > int(origin.source_message_id or 0):
                record_telegram_offer(hearth_db_store(self._settings.data_dir), origin, fact, delivered_id)
                return
        except BadRequest:
            logger.warning("Telegram rejected the memory offer")
            return
        except NetworkError:
            pass
        except (ChannelNotReadyError, TelegramError, OSError):
            logger.warning("Telegram memory offer delivery could not be confirmed")
            return
        try:
            await self.send(OutboundMessage(
                channel="telegram", chat_id=origin.chat_id, content="I couldn't confirm delivery of that memory offer.",
            ))
        except (ChannelNotReadyError, TelegramError, OSError):
            logger.warning("Telegram memory offer delivery could not be confirmed")

    def _memory_caption(self, message: object, chat_id: int, caption: str | PhotoCaption) -> ReminderTurnContext | None:
        sender = getattr(message, "from_user", None)
        message_id = getattr(message, "message_id", None)
        if (
            memory_learn_enabled() and type(message_id) is int and message_id > 0
            and getattr(getattr(message, "chat", None), "type", None) == "private"
            and getattr(sender, "id", None) == chat_id and getattr(sender, "is_bot", True) is False
            and getattr(message, "sender_chat", None) is None and getattr(message, "via_bot", None) is None
            and getattr(message, "message_thread_id", None) is None and not _is_forwarded_message(message)
            and (text := sanitize_document_text(caption.text if isinstance(caption, PhotoCaption) else caption))
        ):
            return ReminderTurnContext(str(chat_id), text, source_message_id=str(message_id))
        return None

    async def _offer_caption_fact(self, origin: ReminderTurnContext) -> None:
        memory = hearth_db_store(self._settings.data_dir)
        # A caption must not replace a live delivered offer.
        if telegram_offer_waiting(memory, origin.chat_id):
            return
        if fact := await stage_offer(
            self._settings, memory, origin.user_turn_text,
            telegram_chat_id=origin.chat_id, caption=True,
        ):
            await self._send_memory_offer(origin, fact)

    @property
    def _allowed(self) -> tuple[int, ...]:
        pairing = getattr(self, "_pairing", None)
        return pairing.allowed_chat_ids() if pairing else self._configured_allowed

    async def send(self, msg: OutboundMessage, *, proactive: bool = False) -> None:
        if not pairing_allows(self, msg.chat_id):
            if proactive:
                raise DeliveryRejectedError("Telegram chat is disconnected")
            return
        from hearth_nb.approval_prompt import telegram_outbound_is_literal_approval_confirm
        from hearth_nb.memory.bootstrap import Summary
        from hearth_nb.shortcut_reply import telegram_outbound_is_literal_shortcut_confirm

        content = (msg.content or "").lstrip()
        gate = _TELEGRAM_DELIVERY_GATE.get()
        reprint = isinstance(msg.content, SendApprovalReshow)
        approval_id = msg.content.approval_id if reprint else msg.metadata.get("send_confirm_approval_id")
        pending = gate.get_pending_by_id(msg.chat_id, approval_id) if gate is not None and approval_id else None
        prompt = (
            str(pending.payload.get("confirm_prompt") or "").strip()
            if pending is not None
            else ""
        )
        send_approval = reprint or pending is None or pending.action_type == "send_outbound_message"
        literal = telegram_outbound_is_literal_approval_confirm(
            content
        ) or telegram_outbound_is_literal_shortcut_confirm(content)
        token = _LITERAL_SHORTCUT_CONFIRM.set(literal)
        delivery = None
        if approval_id:
            buttons = approval_button_rows(approval_id) if send_approval else msg.buttons or []
            if send_approval:
                msg = replace(msg, buttons=None)
            # Record delivery under the draft owner, even when another member's
            # message caused this reprint in a group chat.
            owner = pending_approval_owner_user_id(pending) if prompt and pending else ""
            delivery = _SendConfirmDelivery.for_content(
                approval_id,
                owner or None,
                content,
                prompt,
                buttons,
                send_approval=send_approval,
            )
        delivery_token = _SEND_CONFIRM_DELIVERY.set(delivery)
        summary_token = _MEMORY_SUMMARY_IDS.set(ids := [] if isinstance(msg.content, Summary) else None)
        proactive_token = _PROACTIVE_DELIVERY.set(proactive)
        try:
            if delivery and delivery.sections:
                for index, section in enumerate(delivery.sections):
                    await super().send(replace(msg, content=section, media=[] if index else msg.media))
            else:
                await super().send(msg)
            if ids and type(ids[-1]) is int and ids[-1] > 0:
                msg.content.review.message_id = str(ids[-1])
        finally:
            _PROACTIVE_DELIVERY.reset(proactive_token)
            _MEMORY_SUMMARY_IDS.reset(summary_token)
            _LITERAL_SHORTCUT_CONFIRM.reset(token)
            _SEND_CONFIRM_DELIVERY.reset(delivery_token)

    async def send_goal_checkin(self, chat_id: str, body: str) -> None:
        from hearth_nb.goals import GoalDeliveryUnconfirmed

        app = await self._wait_for_app()
        if app is None:
            raise RuntimeError("Telegram is unavailable for goal check-ins")
        if not pairing_allows(self, chat_id):
            raise BadRequest("Telegram chat is disconnected")
        try:
            await app.bot.send_message(chat_id=int(chat_id), text=body)
        except BadRequest:
            raise
        except NetworkError as exc:
            if isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                raise
            # Telegram may have accepted the message before the connection failed.
            raise GoalDeliveryUnconfirmed from None

    async def _call_with_retry(self, fn, *args, **kwargs):
        """HEA-465: re-check the preview's approval before every send attempt."""
        if "chat_id" in kwargs and getattr(self, "_pairing", None):
            transport = fn

            async def fn(*a, **kw):
                if pairing_allows(self, kw["chat_id"]):
                    return await transport(*a, **kw)
                if _PROACTIVE_DELIVERY.get():
                    raise DeliveryRejectedError("Telegram chat is disconnected")

        send_confirm = _SEND_CONFIRM_DELIVERY.get()
        preview_id = _PREVIEW_APPROVAL_ID.get()
        if send_confirm is not None and send_confirm.send_approval:
            preview_id = send_confirm.approval_id
        if not preview_id or "text" not in kwargs:
            sent = await super()._call_with_retry(fn, *args, **kwargs)
            summary_ids = _MEMORY_SUMMARY_IDS.get()
            choice_ids = _MEETING_CHOICE_IDS.get()
            if (summary_ids is not None or choice_ids is not None) and ("text" in kwargs or args == ("sendRichMessage",)):
                message_id = sent.get("message_id") if isinstance(sent, dict) else getattr(sent, "message_id", None)
                if summary_ids is not None:
                    summary_ids.append(message_id)
                if choice_ids is not None:
                    choice_ids.append(message_id if type(message_id) is int else 0)
            return sent
        gate = _TELEGRAM_DELIVERY_GATE.get() or approval_gate_for(self._settings)

        async def send_if_current(*a, **kw):
            # Readiness and retry waits can outlive the preview's pending row.
            if gate.get_pending_by_id(str(kw.get("chat_id")), preview_id) is None:
                return None
            return await fn(*a, **kw)

        return await super()._call_with_retry(send_if_current, *args, **kwargs)

    async def _send_text(
        self,
        chat_id: int,
        text: str,
        reply_params: object = None,
        thread_kwargs: dict[str, int] | None = None,
        render_as_blockquote: bool = False,
        reply_markup: object = None,
    ) -> None:
        send_confirm = _SEND_CONFIRM_DELIVERY.get()
        gate = _TELEGRAM_DELIVERY_GATE.get()
        preview_id = _PREVIEW_APPROVAL_ID.get()
        if send_confirm is not None and send_confirm.send_approval:
            preview_id = send_confirm.approval_id
        preview_gate = (gate or approval_gate_for(self._settings)) if preview_id else None
        closes_prompt = False
        if send_confirm is not None:
            closes_prompt = send_confirm.closes_prompt(text)
            if closes_prompt:
                closes_prompt = gate is not None and gate.get_pending_by_id(
                    str(chat_id), send_confirm.approval_id,
                ) is not None
            # Place the keyboard on the closing chunk.
            if closes_prompt and send_confirm.buttons:
                reply_markup = reply_markup or self._build_keyboard(send_confirm.buttons)
                send_confirm.buttons = []
            else:
                reply_markup = None
        from hearth_nb.mail.drafts import record_draft_confirmation, telegram_draft_turn

        draft_turn = telegram_draft_turn.get()
        draft_id = (
            draft_turn.saved_draft_id
            if draft_turn and text.startswith(("Saved a draft in Mail.", "Updated the draft in Mail."))
            else ""
        )
        if (_LITERAL_SHORTCUT_CONFIRM.get() or draft_id) and not render_as_blockquote:
            app = self._require_app()
            sent = await self._call_with_retry(
                app.bot.send_message,
                chat_id=chat_id,
                text=text,
                reply_parameters=reply_params,
                reply_markup=reply_markup,
                **(thread_kwargs or {}),
            )
            message_id = getattr(sent, "message_id", None)
            if message_id is None:
                return
            calendar_receipt = _CALENDAR_CONFIRM_IDS.get()
            if calendar_receipt is not None and type(message_id) is int and message_id > 0:
                stored_prompt, receipts = calendar_receipt
                if "Reply **yes" in text and stored_prompt in text:
                    receipts.append(message_id)
            calendar_chunks = _CALENDAR_CONFIRM_CHUNKS.get()
            if calendar_chunks is not None:
                calendar_chunks.append((text, message_id, reply_markup is not None))
            if draft_id and isinstance(message_id, int):
                await asyncio.to_thread(
                    record_draft_confirmation, str(chat_id), self._settings.data_dir, draft_id, message_id,
                )
            # Only a closing chunk is a reply target and completes delivery.
            if (
                closes_prompt and send_confirm is not None
                and gate is not None
            ):
                if not gate.mark_confirm_delivered(
                    send_confirm.approval_id,
                    chat_id=str(chat_id),
                    user_id=send_confirm.user_id,
                    message_ids=[int(message_id)],
                ):
                    return
            self._store_confirm_message_from_send(
                chat_id=chat_id, message_id=message_id, reply_markup=reply_markup
            )
            return
        if preview_gate is not None and preview_gate.get_pending_by_id(str(chat_id), preview_id) is None:
            return
        await super()._send_text(
            chat_id,
            text,
            reply_params,
            thread_kwargs,
            render_as_blockquote=render_as_blockquote,
            reply_markup=reply_markup,
        )

    def _build_keyboard(self, buttons: list[list[str]]) -> InlineKeyboardMarkup | None:
        if not buttons or not self.config.inline_keyboards:
            return None
        if nb_confirm_buttons_enabled():
            keyboard = build_approval_inline_keyboard(buttons)
            if keyboard is not None:
                return keyboard
        if not any(
            _BOUND_SHORTCUT_BUTTON.fullmatch(label) for row in buttons for label in row
        ):
            return super()._build_keyboard(buttons)

        def _button(label: str) -> InlineKeyboardButton:
            match = _BOUND_SHORTCUT_BUTTON.fullmatch(label)
            display = match.group(1) if match else label
            return InlineKeyboardButton(
                display, callback_data=self._safe_callback_data(label)
            )

        return InlineKeyboardMarkup([[_button(label) for label in row] for row in buttons])

    def _store_confirm_message_from_send(
        self,
        *,
        chat_id: int,
        message_id: int | None,
        reply_markup: object | None,
    ) -> None:
        gate = _TELEGRAM_DELIVERY_GATE.get()
        if gate is None or message_id is None or reply_markup is None:
            return
        keyboard = getattr(reply_markup, "inline_keyboard", None)
        if not keyboard:
            return
        for row in keyboard:
            for button in row:
                parsed = parse_approval_callback_data(str(getattr(button, "callback_data", "") or ""))
                if parsed is None:
                    continue
                _, approval_id = parsed
                gate.store_confirm_message_id(
                    approval_id,
                    chat_id=str(chat_id),
                    message_id=int(message_id),
                )
                return

    def is_allowed(self, sender_id: str) -> bool:
        # Chat id only. Do not consult nanobot's pairing store (that creates
        # ``pairing.json`` under the nanobot home).
        raw = str(sender_id).split("|", 1)[0]
        try:
            chat_id = int(raw)
        except ValueError:
            return False
        return telegram_chat_allowed(
            chat_id, allowed=self._allowed, unrestricted=self._unrestricted
        )

    async def _send_pairing_code_if_private(self, *args: object, **kwargs: object) -> None:
        return

    def _start_typing(self, chat_id: str) -> None:
        if getattr(self, "_pairing", None) is None:
            super()._start_typing(chat_id)

    async def stop(self) -> None:
        if preempted := getattr(self, "_background_preempted_updates", None):
            preempted.clear()
        await super().stop()

    async def _teardown_app(self) -> None:
        if self._pairing:
            with contextlib.suppress(OSError):
                self._pairing.clear_bot()
        await super()._teardown_app()

    async def _start_app(self) -> None:
        if self._pairing:
            self._pairing.clear_bot()
        if self.config.mode != "webhook":
            await super()._start_app()
        else:
            # HEA-349: webhook mode. nanobot registers the webhook without
            # edited_message, so add edits to that first registration (no gap
            # and no second set_webhook), and register the edit handler before
            # the webhook starts accepting updates.
            with _WEBHOOK_EDIT_GUARD_LOCK:
                _install_webhook_edit_wrapper()
            token = _WEBHOOK_EDIT_CHANNEL.set(self)
            try:
                await super()._start_app()
            finally:
                _WEBHOOK_EDIT_CHANNEL.reset(token)
                with _WEBHOOK_EDIT_GUARD_LOCK:
                    _remove_webhook_edit_wrapper()
        if self._app is None:
            return
        if self.config.mode == "polling":
            # HEA-349: the edit guard is installed even when browser actions are
            # off, so edits queued under an earlier subscription cannot reach
            # command handlers after a flag rollback.
            self._app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, self._on_edited_message), group=-1)
        if nb_browser_actions_enabled() and self.config.mode == "polling":
            await self._app.updater.stop()
            await self._app.updater.start_polling(allowed_updates=["message", "callback_query", "edited_message"], error_callback=self._on_polling_error)
        self._app.add_handler(CommandHandler("badreply", self._hearth_on_badreply), group=0)
        self._app.add_handler(CommandHandler("traces", self._hearth_on_traces), group=0)
        if why_enabled():
            self._app.add_handler(CommandHandler("why", self._hearth_on_why), group=0)

        from hearth_nb.flags import is_flag_enabled

        if is_flag_enabled("HEARTH_NB_SEARCH_MY_FILES"):
            self._app.add_handler(MessageHandler(
                filters.Regex(r"^/(?:search-my-files|forget-folder)(?:\s|$)"), self._on_message
            ))
        if self._pairing and self._app is not None:
            self._pairing.install(self._app)

    @prioritize_update
    async def _on_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message = update.message
        user = update.effective_user
        if message is None or user is None:
            return
        chat_id = message.chat.id
        if not telegram_chat_allowed(
            int(chat_id), allowed=self._allowed, unrestricted=self._unrestricted
        ):
            return
        await message.reply_text(
            build_telegram_start_reply(first_name=getattr(user, "first_name", None))
        )

    @prioritize_update
    async def _on_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message = update.message
        if message is None:
            return
        chat_id = message.chat.id
        if not telegram_chat_allowed(
            int(chat_id), allowed=self._allowed, unrestricted=self._unrestricted
        ):
            return
        help_reply = build_telegram_help_reply(web_research_enabled=web_research_enabled_from_env())
        await message.reply_text(help_reply)
        remember_channel_turn(self._settings, str(chat_id), message.text or "/help", help_reply)

    @prioritize_update
    async def _on_callback_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        query = update.callback_query
        user = update.effective_user
        if query is None or user is None:
            return
        message = query.message
        chat_id = getattr(message, "chat_id", None) if message is not None else None
        if chat_id is None:
            return
        if not telegram_chat_allowed(
            int(chat_id), allowed=self._allowed, unrestricted=self._unrestricted
        ):
            return
        label = str(query.data or "")
        if label.startswith(CALLBACK_PREFIX):
            return
        tapping_user = str(getattr(user, "id", None) or "")
        forwarded = _is_forwarded_message(message)
        if nb_confirm_buttons_enabled():
            parsed = parse_approval_callback_data(label)
            if parsed is not None:
                approved, approval_id = parsed
                gate = approval_gate_for(self._settings)
                message_id = getattr(message, "message_id", None)
                row = gate._approval_row_by_id(approval_id)
                browser = row is not None and row.tool in BROWSER_APPROVAL_TOOLS
                if browser:
                    try:
                        await query.answer()
                    except TelegramError:
                        return  # Telegram rejected the tap (e.g. too old): leave the confirm untouched.
                matches_receipt = False
                proof = None
                if (row is not None and row.chat_id == str(chat_id) and row.user_id == tapping_user
                        and tapping_user and not forwarded and type(message_id) is int and message_id > 0):
                    payload = row.extra if browser else {**row.args, **row.extra}
                    if browser or row.tool == "send_outbound_message":
                        matches_receipt = message_id in payload.get("send_confirm_message_ids", ())
                    else:
                        matches_receipt = str(message_id) == str(payload.get("confirm_message_id") or "").strip()
                    if browser and matches_receipt:
                        proof = _TELEGRAM_CALLBACK_PROOF.set((str(chat_id), tapping_user, message_id, approval_id))
                try:
                    if not pairing_allows(self, chat_id):
                        return
                    reply = gate.handle_approval_callback(
                        chat_id=str(chat_id), user_id=tapping_user, approved=approved, approval_id=approval_id,
                        message_id=message_id, telegram_forwarded=forwarded,
                    )
                finally:
                    if proof is not None:
                        _TELEGRAM_CALLBACK_PROOF.reset(proof)
                if not browser:
                    with contextlib.suppress(TelegramError):
                        await query.answer()
                reply = await resolve_approval_reply(reply)
                pending = gate.get_pending_by_id(str(chat_id), approval_id)
                if isinstance(reply, ApprovalReshow) and (
                    reply.approval_id != approval_id or pending is None
                ):
                    reply = _APPROVAL_CHANGED_MESSAGE
                    pending = None
                gate_token = _TELEGRAM_DELIVERY_GATE.set(gate)
                try:
                    outbound = OutboundMessage(channel="telegram", chat_id=str(chat_id), content=reply)
                    await _send_recording_calendar_confirms(self, outbound, approval_id, pending=pending)
                finally:
                    _TELEGRAM_DELIVERY_GATE.reset(gate_token)
                if (matches_receipt and not isinstance(reply, SendApprovalReshow) and reply != _FORGED_MESSAGE
                        and not isinstance(reply, _BrowserCallbackRefusal)):
                    with contextlib.suppress(BadRequest):
                        await query.edit_message_reply_markup(reply_markup=None)
                return
            await query.answer(LEGACY_CALLBACK_ANSWER)
            return
        await query.answer()
        await self._handle_message(
            sender_id=tapping_user,
            chat_id=str(chat_id),
            content=label,
            metadata={
                "is_callback": True,
                "telegram_forwarded": forwarded,
                "button_label": label,
                "reply_to_message_id": getattr(message, "message_id", None),
                "user_id": getattr(user, "id", None),
            },
            is_dm=getattr(getattr(message, "chat", None), "type", "private") == "private",
        )

    @prioritize_update
    async def _hearth_on_badreply(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        chat = update.effective_chat
        if message is None or chat is None:
            return
        if not telegram_chat_allowed(
            int(chat.id), allowed=self._allowed, unrestricted=self._unrestricted
        ):
            return
        arg_text = " ".join(context.args or [])
        try:
            reply = telegram_badreply_reply(self._settings, int(chat.id), arg_text)
        except Exception:
            logger.warning("/badreply failed", exc_info=True)
            reply = "Could not save an eval draft from that turn."
        if reply is None:
            logger.info("Ignoring /badreply from a non-owner chat")
            return
        await message.reply_text(reply)

    @prioritize_update
    async def _hearth_on_traces(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        chat = update.effective_chat
        if message is None or chat is None:
            return
        if not telegram_chat_allowed(
            int(chat.id), allowed=self._allowed, unrestricted=self._unrestricted
        ):
            return
        try:
            arg_text = " ".join(context.args or [])
            reply = telegram_traces_reply(self._settings, int(chat.id), arg_text)
        except Exception:
            logger.warning("/traces failed", exc_info=True)
            reply = "Could not read traces (see daemon log)."
        if reply is None:
            logger.info("Ignoring /traces from a non-owner chat")
            return
        await message.reply_text(reply)

    @prioritize_update
    async def _hearth_on_why(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        message = update.effective_message
        chat = update.effective_chat
        if message is None or chat is None:
            return
        if not telegram_chat_allowed(
            int(chat.id), allowed=self._allowed, unrestricted=self._unrestricted
        ):
            return
        try:
            reply = telegram_why_reply(self._settings, int(chat.id))
        except Exception:
            logger.warning("/why failed", exc_info=True)
            reply = "Could not explain the last reply (see daemon log)."
        if not reply:
            return
        with trace_db.turn_trace(
            self._settings,
            source="hearth-nb",
            channel="telegram",
            chat_id=str(chat.id),
            user_message=message.text or "/why",
            label=WHY_TURN_LABEL,
        ) as traced:
            traced.intent = "why"
            traced.final_reply = reply
        await message.reply_text(reply)

    @prioritize_update
    async def _forward_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await super()._forward_command(update, context)

    async def _process_forward_command(self, update: object) -> None:
        """Nanobot agent slash commands never enter the Hearth bus."""
        del update

    async def _handle_message(
        self,
        sender_id: str,
        chat_id: str,
        content: str,
        media: list[str] | None = None,
        metadata: dict | None = None,
        session_key: str | None = None,
        is_dm: bool = False,
        authorization_id: str | None = None,
        require_existing_session: bool = False,
        session_generation: str | None = None,
    ) -> bool:
        del sender_id, is_dm, authorization_id
        inbound = self._build_inbound_message(
            chat_id,
            content,
            media=media,
            metadata=metadata,
            session_key=session_key,
            session_generation=session_generation,
            require_existing_session=require_existing_session,
        )
        if inbound is None:
            return False
        _PUBLISHED_INBOUND.set(inbound)
        await self.bus.publish_inbound(inbound)
        return True

    def _build_inbound_message(
        self,
        chat_id: str,
        content: str,
        *,
        media: list[str] | None = None,
        metadata: dict | None = None,
        session_key: str | None = None,
        session_generation: str | None = None,
        require_existing_session: bool = False,
    ) -> InboundMessage | None:
        """Apply the chat allowlist and build the bus message; None when the chat is dropped."""
        try:
            numeric = int(str(chat_id))
        except ValueError:
            return None
        if not telegram_chat_allowed(
            numeric, allowed=self._allowed, unrestricted=self._unrestricted
        ):
            logger.info("dropping telegram chat_id=%s", numeric)
            return None
        # streaming stays off, so the bus message does not ask for early deltas.
        inbound_meta = dict(metadata or {})
        # HEA-333: only the text adapter below may vouch for prefetch eligibility.
        strip_untrusted_prefetch_eligibility(inbound_meta)
        inbound = InboundMessage(
            channel=self.name,
            sender_id=str(numeric),
            chat_id=str(numeric),
            content=content,
            media=list(media or []),
            metadata=inbound_meta,
            session_key_override=session_key,
            session_generation=session_generation,
            require_existing_session=require_existing_session,
        )
        return inbound

    @prioritize_update
    async def _on_edited_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """PTB entry for edits: handle cancel-on-edit, then stop later handlers.

        PTB command handlers also match edited messages, so an edit must not
        continue to group 0. Direct callers of _on_message are unaffected.
        """
        try:
            await self._on_message(update, context)
        except Exception as exc:
            # Surface a failed cancellation through PTB's error handling
            # instead of dropping it, then still stop later handlers.
            application = getattr(context, "application", None)
            if application is None:
                raise
            logger.warning("telegram edit handling failed", exc_info=True)
            await application.process_error(update, exc)
        raise ApplicationHandlerStop

    async def _on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if (edit := getattr(update, "edited_message", None)) is None:
            data_dir = getattr(getattr(self, "_settings", None), "data_dir", None)
            if active_scheduler(data_dir) is not None:
                message = getattr(update, "message", None)
                chat_id = getattr(message, "chat_id", None) or getattr(getattr(message, "chat", None), "id", None)
                if self.is_allowed(str(chat_id)):
                    async with foreground(data_dir) as was_running:
                        # An existing queue worker may process this update in a different context.
                        if was_running and getattr(update, "effective_user", None):
                            self._background_preempted_updates.add(id(update))
                        return await super()._on_message(update, context)
            return await super()._on_message(update, context)
        if (
            not getattr(edit, "text", None)
            or getattr(edit, "photo", None)
            or getattr(edit, "document", None) is not None
            or getattr(edit, "caption", None) is not None
            or _is_forwarded_message(edit)
        ):
            return
        if nb_browser_actions_enabled() and self.is_allowed(str(edit.chat_id)):
            gate = approval_gate_for(self._settings)
            pending = gate.get_pending(str(edit.chat_id))
            sender_id = _attributable_user_id(getattr(getattr(update, "effective_user", None), "id", None))
            if (
                pending
                and pending.action_type in BROWSER_APPROVAL_TOOLS
                and sender_id
                and getattr(edit, "sender_chat", None) is None
                and sender_id == pending.user_id
            ):
                ids = pending.payload.get("send_confirm_message_ids", ())
                start = pending.payload.get("request_message_id") or 0
                if edit.message_id in ids or edit.message_id >= start:
                    gate.handle_user_reply(str(edit.chat_id), "no", user_id=pending.user_id, expected_approval_id=pending.action_id)

    @prioritize_update
    async def _process_message_update(self, update: object) -> None:
        update_key = id(update)
        preempted = getattr(self, "_background_preempted_updates", None)
        was_running = preempted is not None and update_key in preempted
        if was_running:
            preempted.discard(update_key)
        message = getattr(update, "message", None)
        user = getattr(update, "effective_user", None)
        if message is None or user is None:
            return
        chat = getattr(message, "chat", None)
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None and chat is not None:
            chat_id = getattr(chat, "id", None)
        if chat_id is None:
            return
        if not self.is_allowed(str(chat_id)) or (getattr(self, "_pairing", None) and private_user(update) is None):
            logger.info("dropping telegram chat_id=%s", chat_id)
            return
        raw_text = getattr(message, "text", None) or ""
        user_id = _attributable_user_id(getattr(user, "id", None))
        settings = getattr(self, "_settings", None)
        data_dir = getattr(settings, "data_dir", None)
        action = control_intent(raw_text) if data_dir is not None else None
        if action and user_id and not _is_forwarded_message(message):
            if action != "status" and not (
                getattr(chat, "type", None) == "private"
                and getattr(user, "is_bot", True) is False
                and user_id == str(chat_id) == str(telegram_owner_chat_id(settings))
            ):
                reply = "Only the bot owner can pause or resume background thinking in a private chat."
            else:
                reply = await control_reply(data_dir, action, was_running=was_running)
            topic = getattr(message, "message_thread_id", None)
            metadata = {"message_thread_id": topic} if topic is not None else {}
            await self.send(
                OutboundMessage(channel="telegram", chat_id=str(chat_id), content=reply, metadata=metadata)
            )
            remember_channel_turn(settings, str(chat_id), raw_text, reply)
            return

        from hearth_nb.photos import photos_enabled

        if photos_enabled():
            photo = getattr(message, "photo", None)
            # python-telegram-bot sets ``photo`` to an empty tuple on text messages.
            if photo:
                await self._process_inbound_photo(message, int(chat_id), photo)
                return
        document = getattr(message, "document", None)
        if document is not None:
            await self._process_inbound_document(message, int(chat_id), document)
            return
        voice = getattr(message, "voice", None)
        enhanced_voice = voice_actions_enabled()
        private_chat = getattr(chat, "type", None) == "private"
        if enhanced_voice and private_chat:
            media = voice if voice is not None else getattr(message, "audio", None)
            if media is not None:
                await self._process_inbound_voice(
                    message, int(chat_id), media, enhanced=True, audio=voice is None, sender_id=user_id,
                )
                return
        if voice is not None:
            from hearth_nb.voice import voice_notes_enabled

            if voice_notes_enabled():
                await self._process_inbound_voice(message, int(chat_id), voice)
            return
        text = str(raw_text).strip()
        command, *args = text.split(maxsplit=1) or [""]
        if command in {"/search-my-files", "/forget-folder"}:
            from hearth_nb.flags import is_flag_enabled

            if is_flag_enabled("HEARTH_NB_SEARCH_MY_FILES"):
                from hearth_nb.documents.file_index import run_command
                if getattr(chat, "type", None) == "private" and int(chat_id) == telegram_owner_chat_id(self._settings):
                    reply = await asyncio.to_thread(
                        run_command, self._settings.data_dir, self._settings.ollama_model, command, args[0] if args else ""
                    )
                    await self.send(OutboundMessage(channel="telegram", chat_id=str(chat_id), content=reply))
                return
        if not text or text.startswith("/"):
            return
        reply_target_text: str | None = None
        reply_to_id = _reply_to_message_id(message, int(chat_id))
        if reply_to_id:
            reply_to = getattr(message, "reply_to_message", None)
            reply_target_text = str(
                getattr(reply_to, "text", None) or getattr(reply_to, "caption", None) or ""
            ).strip() or None
        is_private = getattr(chat, "type", "private") == "private"
        meta: dict[str, object] = {
            "message_id": getattr(message, "message_id", None),
            "user_id": getattr(user, "id", None),
        }
        if _is_forwarded_message(message):
            meta["telegram_forwarded"] = True
        if getattr(message, "via_bot", None) is not None:
            meta["telegram_via_bot"] = True
        if reply_to_id is not None:
            meta["reply_to_message_id"] = reply_to_id
        voice_review_text = enhanced_voice and text.lower().startswith(("confirm voice ", "cancel voice "))
        if voice_review_text and private_chat:
            meta["telegram_private_chat"] = True
        if (document_creation_enabled() or voice_review_text) and (topic := getattr(message, "message_thread_id", None)):
            meta["message_thread_id"] = topic
        if reply_target_text:
            meta["reply_target_text"] = reply_target_text
        # HEA-333: only this text handler grants prefetch eligibility, and only for a
        # message that passes the strict allowlist here. It publishes through the shared
        # _handle_message (so callers that wrap it still see text turns) and mints the
        # grant for the exact message object that call published.
        published = _PUBLISHED_INBOUND.set(None)
        try:
            await self._handle_message(
                sender_id=str(getattr(user, "id", chat_id)),
                chat_id=str(chat_id),
                content=text,
                metadata=meta,
                is_dm=is_private,
            )
            inbound = _PUBLISHED_INBOUND.get()
        finally:
            _PUBLISHED_INBOUND.reset(published)
        if inbound is not None and _message_prefetch_eligible(message, user, int(chat_id)):
            _mint_text_adapter_prefetch_eligible(inbound)
        elif inbound is not None and reply_to_id and _message_prefetch_eligible(message, user, int(chat_id), reply=True):
            bind_memory_reply(inbound)

    async def _process_inbound_voice(
        self, message: object, chat_id: int, voice: object, *,
        enhanced: bool = False, audio: bool = False, sender_id: str = "",
    ) -> None:
        from hearth_nb.voice.telegram_voice import (
            VOICE_OVERSIZE_REPLY,
            make_voice_download_dir,
            prepare_voice_turn,
            voice_oversize,
            voice_temp_cleanup,
        )

        duration = getattr(voice, "duration", None)
        file_size = getattr(voice, "file_size", None)
        if enhanced and hasattr(duration, "total_seconds"):
            duration = duration.total_seconds()
        topic = getattr(message, "message_thread_id", None) if enhanced else None
        topic_meta = {"message_thread_id": topic} if topic else {}
        if enhanced and voice_oversize(duration, file_size):
            await self.send(OutboundMessage(
                channel="telegram", chat_id=str(chat_id), content=VOICE_OVERSIZE_REPLY, metadata=topic_meta,
            ))
            return
        tmp_dir: Path | None = None
        try:
            if self._app is None:
                from hearth_nb.voice.telegram_voice import VOICE_DOWNLOAD_ERROR_REPLY

                await self.send(
                    OutboundMessage(
                        channel="telegram", chat_id=str(chat_id), content=VOICE_DOWNLOAD_ERROR_REPLY
                    )
                )
                return
            tmp_dir = make_voice_download_dir(self._settings)
            suffix = ".ogg"
            if enhanced:
                from hearth_nb.voice.actions import voice_audio_suffix, voice_save_requested

                suffix = voice_audio_suffix(getattr(voice, "file_name", None), audio=audio)
            path = tmp_dir / f"voice{suffix}"
            file_id = getattr(voice, "file_id")
            tg_file = await self._app.bot.get_file(file_id)
            await tg_file.download_to_drive(custom_path=str(path))
            transcript, meta, immediate = await prepare_voice_turn(
                self._settings,
                download_path=path,
                duration_sec=int(duration) if duration is not None else None,
                declared_bytes=int(file_size) if file_size is not None else None,
            )
            if enhanced:
                voice_temp_cleanup(tmp_dir, required=True)
                tmp_dir = None
            if immediate is not None:
                await self.send(
                    OutboundMessage(channel="telegram", chat_id=str(chat_id), content=immediate, metadata=topic_meta)
                )
                try:
                    remember_channel_turn(self._settings, str(chat_id), transcript or "", immediate)
                except Exception:
                    # The reply is already delivered; a history write failure must not send a second reply.
                    logger.warning("Telegram voice history write failed", exc_info=True)
                return
            if not transcript:
                return
            is_private = getattr(getattr(message, "chat", None), "type", "private") == "private"
            meta["message_id"] = getattr(message, "message_id", None)
            meta["user_id"] = getattr(getattr(message, "from_user", None), "id", None)
            if enhanced:
                meta.update(topic_meta, voice_action_request=True, user_id=sender_id)
                meta["telegram_private_chat"] = getattr(getattr(message, "chat", None), "type", None) == "private"
                if voice_save_requested(transcript, getattr(message, "caption", None) or ""):
                    meta.update(voice_save_file_id=file_id, voice_audio_suffix=suffix)
            if _is_forwarded_message(message):
                meta["telegram_forwarded"] = True
            if (reply_to_id := _reply_to_message_id(message, chat_id)) is not None:
                meta["reply_to_message_id"] = reply_to_id
            await self._handle_message(
                sender_id=str(chat_id),
                chat_id=str(chat_id),
                content=transcript,
                metadata=meta,
                is_dm=is_private,
            )
        except Exception:
            from hearth_nb.voice.telegram_voice import VOICE_DOWNLOAD_ERROR_REPLY

            logger.warning("Telegram voice download failed", exc_info=True)
            await self.send(
                OutboundMessage(
                    channel="telegram", chat_id=str(chat_id), content=VOICE_DOWNLOAD_ERROR_REPLY
                )
            )
        finally:
            voice_temp_cleanup(tmp_dir)

    async def _process_inbound_photo(
        self, message: object, chat_id: int, photo: object
    ) -> None:
        from hearth_nb.photos.limits import (
            PHOTO_DOWNLOAD_ERROR_REPLY,
            max_photo_bytes,
            oversize_photo_reply,
        )
        from hearth_nb.photos.pipeline import deliver_inbound_photo_turn
        from hearth_nb.photos.telegram_photo import (
            caption_from_message,
            largest_photo_file_id,
            make_photo_download_dir,
            photo_temp_cleanup,
        )
        caption = caption_from_message(message)
        if memory_caption := getattr(self, "_memory_caption", lambda *_: None)(message, chat_id, caption):
            caption = caption._replace(text="") if isinstance(caption, PhotoCaption) else ""
        raw_message_id = getattr(message, "message_id", None)
        telegram_message_id = (
            str(raw_message_id)
            if raw_message_id is not None and str(raw_message_id).strip()
            else None
        )
        file_id = largest_photo_file_id(photo if isinstance(photo, (list, tuple)) else [photo])
        file_size = None
        if isinstance(photo, (list, tuple)) and photo:
            file_size = getattr(max(photo, key=lambda p: getattr(p, "file_size", 0) or 0), "file_size", None)
        tmp_dir: Path | None = None
        try:
            if self._app is None or not file_id:
                await self.send(
                    OutboundMessage(
                        channel="telegram",
                        chat_id=str(chat_id),
                        content=PHOTO_DOWNLOAD_ERROR_REPLY,
                    )
                )
                return
            byte_limit = max_photo_bytes()
            if file_size is not None and int(file_size) > byte_limit:
                await self.send(
                    OutboundMessage(
                        channel="telegram",
                        chat_id=str(chat_id),
                        content=oversize_photo_reply(byte_limit),
                    )
                )
                return
            tmp_dir = make_photo_download_dir(self._settings.data_dir)
            path = tmp_dir / "photo.jpg"
            tg_file = await self._app.bot.get_file(file_id)
            await tg_file.download_to_drive(custom_path=str(path))
            reply = await deliver_inbound_photo_turn(
                self._settings,
                str(chat_id),
                caption,
                download_path=path,
                declared_bytes=int(file_size) if file_size is not None else None,
                telegram_message_id=telegram_message_id,
            )
            if reply:
                await self.send(
                    OutboundMessage(channel="telegram", chat_id=str(chat_id), content=reply)
                )
                if memory_caption is not None:
                    await self._offer_caption_fact(memory_caption)
        except Exception:
            logger.warning("Telegram photo download failed", exc_info=True)
            await self.send(
                OutboundMessage(
                    channel="telegram",
                    chat_id=str(chat_id),
                    content=PHOTO_DOWNLOAD_ERROR_REPLY,
                )
            )
        finally:
            photo_temp_cleanup(tmp_dir)

    async def _process_inbound_image_document(
        self, message: object, chat_id: int, document: object
    ) -> None:
        from hearth_nb.documents.files import make_download_dir
        from hearth_nb.documents.classify import safe_display_name
        from hearth_nb.photos.limits import (
            PHOTO_DOWNLOAD_ERROR_REPLY,
            max_photo_bytes,
            oversize_photo_reply,
        )
        from hearth_nb.photos.pipeline import deliver_inbound_photo_turn
        from hearth_nb.photos.telegram_photo import caption_from_message, photo_temp_cleanup
        caption = caption_from_message(message)
        if memory_caption := getattr(self, "_memory_caption", lambda *_: None)(message, chat_id, caption):
            caption = caption._replace(text="") if isinstance(caption, PhotoCaption) else ""
        raw_message_id = getattr(message, "message_id", None)
        telegram_message_id = (
            str(raw_message_id)
            if raw_message_id is not None and str(raw_message_id).strip()
            else None
        )
        file_name = getattr(document, "file_name", None)
        mime_type = getattr(document, "mime_type", None)
        filename = fallback_filename(file_name, mime_type)
        file_size = getattr(document, "file_size", None)
        tmp_dir: Path | None = None
        try:
            if self._app is None:
                await self.send(
                    OutboundMessage(
                        channel="telegram",
                        chat_id=str(chat_id),
                        content=PHOTO_DOWNLOAD_ERROR_REPLY,
                    )
                )
                return
            byte_limit = max_photo_bytes()
            if file_size is not None and int(file_size) > byte_limit:
                await self.send(
                    OutboundMessage(
                        channel="telegram",
                        chat_id=str(chat_id),
                        content=oversize_photo_reply(byte_limit),
                    )
                )
                return
            tmp_dir = make_download_dir(self._settings.data_dir)
            path = tmp_dir / safe_display_name(filename or "photo.jpg")
            tg_file = await self._app.bot.get_file(getattr(document, "file_id"))
            await tg_file.download_to_drive(custom_path=str(path))
            reply = await deliver_inbound_photo_turn(
                self._settings,
                str(chat_id),
                caption,
                download_path=path,
                declared_bytes=int(file_size) if file_size is not None else None,
                telegram_message_id=telegram_message_id,
            )
            if reply:
                await self.send(
                    OutboundMessage(channel="telegram", chat_id=str(chat_id), content=reply)
                )
                if memory_caption is not None:
                    await self._offer_caption_fact(memory_caption)
        except Exception:
            logger.warning("Telegram image document download failed", exc_info=True)
            await self.send(
                OutboundMessage(
                    channel="telegram",
                    chat_id=str(chat_id),
                    content=PHOTO_DOWNLOAD_ERROR_REPLY,
                )
            )
        finally:
            photo_temp_cleanup(tmp_dir)

    async def _process_inbound_document(
        self, message: object, chat_id: int, document: object
    ) -> None:
        """Mirror ``hearth_daemon.channels.telegram_adapter._on_document`` limits."""
        caption = str(getattr(message, "caption", None) or "").strip()
        file_name = getattr(document, "file_name", None)
        mime_type = getattr(document, "mime_type", None)
        from hearth_nb.photos import photos_enabled
        from hearth_nb.photos.classify import is_image_document

        if photos_enabled() and is_image_document(
            fallback_filename(file_name, mime_type), mime_type
        ):
            await self._process_inbound_image_document(message, int(chat_id), document)
            return
        if memory_caption := getattr(self, "_memory_caption", lambda *_: None)(message, chat_id, caption):
            caption = ""
        filename = fallback_filename(file_name, mime_type)
        file_key = safe_file_key(
            getattr(document, "file_unique_id", None) or getattr(document, "file_id", "")
        )
        file_size = getattr(document, "file_size", None)
        max_bytes = self._settings.document_max_bytes
        preset: str | None = None
        if file_size is not None and file_size > max_bytes:
            preset = "oversize"
        elif classify_document(filename, mime_type) is None:
            preset = "unsupported"

        tmp_dir: Path | None = None
        path: Path | None = None
        if preset is None:
            if self._app is None:
                preset = "download_error"
            else:
                try:
                    tmp_dir = make_download_dir(self._settings.data_dir)
                    path = tmp_dir / safe_display_name(filename)
                    tg_file = await self._app.bot.get_file(getattr(document, "file_id"))
                    await tg_file.download_to_drive(custom_path=str(path))
                    size = path.stat().st_size if path.is_file() else -1
                    if size > max_bytes:
                        preset = "oversize"
                    logger.info("Telegram document downloaded bytes=%s", size)
                except Exception as exc:
                    logger.warning(
                        "Telegram document download failed reason=download_error error_type=%s",
                        type(exc).__name__,
                    )
                    preset = "download_error"
                    path = None
        else:
            logger.info(
                "Telegram document rejected reason=%s bytes=%s",
                preset,
                file_size if file_size is not None else -1,
            )

        inbound = InboundDocument(
            filename=filename,
            file_key=file_key,
            path=path,
            mime_type=mime_type,
            declared_bytes=file_size,
            preset_reason=preset,
        )
        try:
            await self._deliver_document_turn(str(chat_id), caption, inbound)
            if memory_caption is not None:
                await self._offer_caption_fact(memory_caption)
        finally:
            if tmp_dir is not None and tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

    async def _deliver_document_turn(
        self, chat_id: str, caption: str, document: InboundDocument
    ) -> None:
        immediate = immediate_document_reply(self._settings, document)
        if immediate is not None:
            await self.send(
                OutboundMessage(channel="telegram", chat_id=chat_id, content=immediate)
            )
            return
        reply = await deliver_inbound_document_turn(
            self._settings, chat_id, caption, document
        )
        await self.send(OutboundMessage(channel="telegram", chat_id=chat_id, content=reply))


def build_telegram_channel(settings: HearthSettings, token: str) -> HearthTelegramChannel:
    """In-memory channel. Redirects nanobot's home before any channel import side effect."""
    if not token or not str(token).strip():
        raise RuntimeError("Telegram bot token is empty")
    bootstrap_hearth_nb(settings)
    blocked = [
        name
        for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing")
        if name in sys.modules
    ]
    if blocked:
        raise RuntimeError(f"hearth-nb telegram must not import {', '.join(blocked)}")
    config = TelegramConfig(
        enabled=True,
        token=str(token).strip(),
        mode="polling",
        allow_from=[],
        streaming=False,
        inline_keyboards=True,
        rich_messages=False,
        reply_to_message=False,
        react_emoji="",
        use_proxy=False,
    )
    return HearthTelegramChannel(config, MessageBus(), settings)


def _goal_delivery_kwargs(channel: HearthTelegramChannel) -> dict[str, object]:
    from hearth_nb.flags import goals_enabled

    options: dict[str, object] = {"goal_delivery": channel.send_goal_checkin} if goals_enabled() else {}
    if getattr(channel, "_pairing", None):
        options["chat_allowed"] = channel.is_allowed
    return options


async def accept_telegram_update(channel: HearthTelegramChannel, update: object) -> None:
    """Feed one Telegram update through the channel's message handler."""
    await channel._on_message(update, None)  # noqa: SLF001 — nanobot's PTB entry


async def deliver_turn(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
    message: InboundMessage,
    *,
    integrity_out: list | None = None,
    prior_messages: list[tuple[str, str]] | None = None,
) -> None:
    """Run one bus message through chat() and send the finalized reply once."""
    remember_token_for_traces(settings, token)
    chat_id = str(message.chat_id)
    gate = approval_gate_for(settings)
    meta = dict(message.metadata or {})
    # Direct bus callers carry the sender on the message. Telegram updates set
    # the metadata key explicitly, including when the sender is unavailable.
    approval_user_id = _attributable_user_id(meta.get("user_id", message.sender_id))
    from hearth_nb.approvals import bind_approval_user_id
    from hearth_nb.mail.drafts import TelegramDraftTurn, telegram_draft_turn
    from hearth_nb.send.flags import nb_send_enabled

    forwarded = meta.get("telegram_forwarded")
    user_token = bind_approval_user_id(approval_user_id)
    gate_token = _TELEGRAM_DELIVERY_GATE.set(gate if approval_user_id and not forwarded else None)
    draft_turn = TelegramDraftTurn(meta.get("reply_to_message_id")) if nb_send_enabled() else None
    draft_token = telegram_draft_turn.set(draft_turn)
    typed = not any(meta.get(key) for key in ("telegram_forwarded", "is_callback", "inbound_voice", "inbound_audio", "telegram_batched"))
    proof = _TELEGRAM_REPLY_IDS.set((meta.get("message_id"), meta.get("reply_to_message_id")) if typed else None)
    choice_token = telegram_meeting_choice_turn.set(
        TelegramMeetingChoiceTurn(meta.get("reply_to_message_id"))
        if typed and approval_user_id and flag_env_value(CHOICE_DELIVERY_FLAG) else None
    )
    voice = _TELEGRAM_VOICE_REPLY.set(any(meta.get(key) for key in ("inbound_voice", "inbound_audio", "voice_low_confidence")))
    priority = contextlib.AsyncExitStack()
    try:
        await priority.enter_async_context(foreground(getattr(settings, "data_dir", None)))
        if not pairing_allows(channel, chat_id):
            return
        if voice_actions_enabled():
            from hearth_nb.voice.actions import VOICE_REVIEW, process_voice_request, review_voice_request

            voice_reply = None
            try:
                if meta.get("voice_action_request"):
                    voice_reply = await process_voice_request(settings, message, approval_user_id)
                elif VOICE_REVIEW.fullmatch(message.content):
                    bot = getattr(getattr(channel, "_app", None), "bot", None)
                    voice_reply = await review_voice_request(
                        settings, message, approval_user_id, bot, action_pending=gate.has_pending(chat_id),
                    )
            except Exception as exc:
                logger.warning("Telegram voice request failed (%s)", type(exc).__name__)
                voice_reply = "I couldn't process that voice request. Please try again."
            if isinstance(voice_reply, InboundMessage):
                await deliver_turn(
                    channel, settings, token, voice_reply,
                    integrity_out=integrity_out, prior_messages=prior_messages,
                )
                return
            if voice_reply is not None:
                topic = meta.get("message_thread_id")
                voice_reply = block_system_prompt_leak_reply(_scrub(sanitize_assistant_reply(voice_reply), (token,)))
                await channel.send(OutboundMessage(
                    channel="telegram", chat_id=chat_id, content=voice_reply,
                    metadata={"message_thread_id": topic} if topic else {},
                ))
                return
        elif meta.get("voice_action_request"):
            return
        await _deliver_turn_body(
            channel,
            settings,
            token,
            message,
            gate=gate,
            chat_id=chat_id,
            meta=meta,
            approval_user_id=approval_user_id,
            integrity_out=integrity_out,
            prior_messages=prior_messages,
        )
    finally:
        from hearth_nb.approvals import _APPROVAL_USER_ID

        _TELEGRAM_DELIVERY_GATE.reset(gate_token)
        _APPROVAL_USER_ID.reset(user_token)
        telegram_draft_turn.reset(draft_token)
        _TELEGRAM_REPLY_IDS.reset(proof)
        telegram_meeting_choice_turn.reset(choice_token)
        _TELEGRAM_VOICE_REPLY.reset(voice)
        await priority.aclose()


async def _deliver_turn_body(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
    message: InboundMessage,
    *,
    gate: ApprovalGate,
    chat_id: str,
    meta: dict,
    approval_user_id: str,
    integrity_out: list | None,
    prior_messages: list[tuple[str, str]] | None,
) -> None:
    from hearth_nb.approvals import (
        _shortcut_confirm_reply,
        parse_bound_confirmation,
    )

    confirmation = parse_bound_confirmation(message.content)
    uncertain_confirmation = meta.get("voice_low_confidence") and confirmation is not None
    local_voice = meta.get("voice_action_reviewed") is True and meta.get("voice_web_restricted") is True
    # chat() checks approvals again, even if there is no pending approval here.
    pending_before = getattr(gate, "get_pending", lambda _: None)(chat_id)
    initial_approval_id = pending_before.action_id if pending_before else ""
    send_pending = pending_before is not None and pending_before.action_type == "send_outbound_message"
    forwarded = meta.get("telegram_forwarded")
    forwarded_approval = forwarded and confirmation is not None
    message_ids = (meta.get("message_id"), meta.get("reply_to_message_id"))
    if (
        os.environ.get(WORD_SAVE_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}
        and approval_user_id == chat_id
        and chat_id in map(str, channel._allowed)
    ):
        trusted_reply = memory_reply_target(message)
        if telegram_prefetch_eligible(message) or trusted_reply is not None:
            async def send_word_reply(text: str) -> int:
                if int(chat_id) not in channel._allowed:
                    return 0
                app = channel._require_app()
                sent = await channel._call_with_retry(app.bot.send_message, chat_id=int(chat_id), text=text)
                return getattr(sent, "message_id", 0)

            if await word_save_turn(
                settings, channel._pending_word_saves, approval_user_id, message.content,
                trusted_reply, other_approval=pending_before is not None, send=send_word_reply,
            ):
                return
    memory_draft = None
    message_id, reply_id = message_ids
    if (
        not local_voice and memory_learn_enabled() and approval_user_id == chat_id
        and type(message_id) is int and message_id > 0
    ):
        unthreaded = reply_id is None and telegram_prefetch_eligible(message)
        if unthreaded or (type(reply_id) is int and reply_id > 0 and memory_reply_target(message) == reply_id):
            memory = hearth_db_store(settings.data_dir)
            if decision := resolve_telegram_offer(memory, chat_id, message.content, message_id=message_id, target_id=reply_id):
                reply = complete_memory_offer(memory, decision)
                reply = guard_memory_reply(reply) if decision[0] else reply
                await channel.send(OutboundMessage(channel="telegram", chat_id=chat_id, content=reply))
                remember_channel_turn(settings, chat_id, message.content, reply)
                return
            if (
                unthreaded and not pending_before and memory_offer_answer(message.content) is not None
                and telegram_offer_waiting(memory, chat_id)
            ):
                await channel.send(OutboundMessage(
                    channel="telegram", chat_id=chat_id, content="Please reply directly to the memory offer with yes or no.",
                ))
                return
            if unthreaded and not pending_before:
                memory_draft = TelegramOfferDraft()
    browser_reply = getattr(gate, "browser_reply_id", lambda *_: None)(chat_id, message.content, pending_before, message_ids[1])
    unverified_thread = confirmation and message_ids[1] is not None and _TELEGRAM_REPLY_IDS.get() is None
    if not local_voice and approval_user_id and (
        forwarded_approval
        or (not forwarded and (gate.has_pending(chat_id) or pending_before or browser_reply or unverified_thread))
    ):
        from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context

        set_reminder_turn_context(
            ReminderTurnContext(
                chat_id=chat_id,
                user_turn_text=message.content,
                source_message_id=None,
            )
        )
        decision: str | None = None
        redraft_id = ""
        try:
            if forwarded_approval or (browser_reply and uncertain_confirmation):
                if pending_before is not None:
                    decision = _shortcut_confirm_reply(pending_before)
            elif send_pending and pending_before is not None:
                from hearth_nb.send_turn import redraft_pending_send_from_edit

                if uncertain_confirmation:
                    decision = _shortcut_confirm_reply(pending_before)
                else:
                    with capture_approval_requests(gate, chat_id) as requests:
                        decision = await redraft_pending_send_from_edit(
                            message.content,
                            pending=pending_before,
                            approval_gate=gate,
                            chat_id=chat_id,
                            acting_user_id=approval_user_id,
                        )
                    if requests:
                        redraft_id = requests[-1]
            if decision is None and not forwarded_approval:
                if pending_before is None and not browser_reply:
                    if confirmation is not None and not uncertain_confirmation:
                        decision = _APPROVAL_CHANGED_MESSAGE
                elif not send_pending or confirmation is not None:
                    decision = gate.handle_user_reply(
                        chat_id,
                        message.content,
                        user_id=approval_user_id,
                        expected_approval_id=pending_before.action_id if pending_before else None,
                        telegram_message_ids=message_ids,
                        telegram_callback=bool(meta.get("is_callback")),
                    )
                    decision = await resolve_approval_reply(decision)
        finally:
            set_reminder_turn_context(None)
        if decision:
            confirm_approval_id = redraft_id or initial_approval_id
            pending_for_confirm = (
                gate.get_pending_by_id(chat_id, confirm_approval_id)
                if confirm_approval_id and decision != _APPROVAL_CHANGED_MESSAGE else None
            )
            if (
                isinstance(decision, ApprovalReshow)
                and (decision.approval_id != confirm_approval_id or pending_for_confirm is None)
            ) or (redraft_id and pending_for_confirm is None):
                decision = _APPROVAL_CHANGED_MESSAGE
                pending_for_confirm = None
            approval_changed = decision == _APPROVAL_CHANGED_MESSAGE
            if (
                not approval_changed
                and pending_before is not None
                and pending_before.action_type == "run_shortcut"
            ):
                from hearth_nb.tools.shortcuts import present_shortcut_user_decision

                decision = present_shortcut_user_decision(decision)
            buttons = approval_buttons_for_pending(pending_for_confirm)
            send_confirm = isinstance(decision, SendApprovalReshow) or (
                pending_for_confirm is not None
                and pending_for_confirm.action_type in BROWSER_APPROVAL_TOOLS | {"send_outbound_message"}
            )
            calendar_reshow = (
                confirmation is None
                and pending_before is not None
                and pending_before.action_type in CALENDAR_APPROVAL_TOOLS
                and pending_before.action_id == confirm_approval_id
                and decision.startswith("I still need an explicit yes or no before I (")
            )
            try:
                calendar_ids = await _send_recording_calendar_confirms(
                    channel,
                    OutboundMessage(
                        channel="telegram",
                        chat_id=chat_id,
                        content=decision,
                        buttons=buttons,
                        metadata={"send_confirm_approval_id": confirm_approval_id}
                        if send_confirm else {},
                    ),
                    confirm_approval_id,
                    pending=pending_for_confirm,
                    user_id=approval_user_id,
                    reshow=calendar_reshow,
                )
            except Exception:
                logger.exception("telegram approval reply send failed")
                return
            from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

            if pending_for_confirm is not None and calendar_ids is not None and not forwarded and not send_confirm:
                mark_confirm_delivered_after_send(
                    gate,
                    chat_id,
                    confirm_approval_id,
                    user_id=approval_user_id,
                    sent_text=decision,
                    buttons=buttons,
                    message_ids=calendar_ids,
                )
            remember_channel_turn(
                settings,
                chat_id,
                message.content,
                decision,
                redact_send_history=send_pending or approval_changed or bool(browser_reply),
            )
            return
        if not send_pending and (pending_before is None or pending_before.action_type != APPLE_NOTES_WRITE_ACTION):
            return
    if uncertain_confirmation:
        # chat() checks approvals again. A draft could have arrived in the meantime.
        await channel.send(OutboundMessage(
            channel="telegram", chat_id=chat_id,
            content="I might have misheard. Please try again or type your reply.",
        ))
        return
    deliveries: list[str] = []
    progress: TelegramTurnProgress | None = None
    if nb_telegram_progress_enabled():
        progress = TelegramTurnProgress(channel, chat_id)
        await progress.start()
    progress_token = bind_telegram_turn_progress(progress) if progress is not None else None
    meta = dict(message.metadata or {})
    requested_approval_id = ""
    approval_scope = contextlib.ExitStack()
    memory_token = telegram_offer_draft.set(memory_draft)
    try:
        from hearth_nb.integrity_hook import TurnIntegrityState

        integrity_state = TurnIntegrityState(user_text=message.content)
        if integrity_out is not None:
            integrity_out.clear()
            integrity_out.append(integrity_state)
        # A reply to a pending approval is never a drafting request.
        if not local_voice and document_creation_enabled() and not gate.has_pending(chat_id):
            from hearth_nb.documents.draft_turn import deliver_draft

            draft_reply = await deliver_draft(settings, channel, message, approval_user_id, integrity_state)
            if draft_reply is not None:
                if draft_reply:
                    await channel.send(OutboundMessage(channel="telegram", chat_id=chat_id, content=draft_reply))
                return
        raw_msg_id = meta.get("message_id")
        source_message_id = (
            str(raw_msg_id) if raw_msg_id is not None and str(raw_msg_id).strip() else None
        )
        raw_reply_target = meta.get("reply_target_text")
        reply_target_text = (
            str(raw_reply_target).strip()
            if raw_reply_target is not None and str(raw_reply_target).strip()
            else None
        )

        async def _proactive_deliver(target_chat: str, body: str) -> None:
            await channel.send(
                OutboundMessage(channel="telegram", chat_id=str(target_chat), content=body), proactive=True
            )

        if not local_voice:
            await ensure_reminder_delivery(settings, _proactive_deliver, **_goal_delivery_kwargs(channel))
        if forwarded:
            from hearth_nb.send_turn import media_caption_turn

            approval_scope.enter_context(media_caption_turn())
        with capture_approval_requests(gate, chat_id) as requests, approval_seen_at_turn_start(initial_approval_id):
            if local_voice:
                from hearth_nb.voice.local_action import run_local_voice_action
            reply = await run_local_voice_action(
                message.content, settings=settings, gate=gate, chat_id=chat_id, user_id=approval_user_id,
                source_message_id=source_message_id, state=integrity_state, deliver=_proactive_deliver,
            ) if local_voice else await chat(
                message.content,
                settings=settings,
                chat_id=chat_id,
                channel_deliveries=deliveries,
                trace_channel="telegram",
                approval_gate=gate,
                source_message_id=source_message_id,
                reply_target_text=reply_target_text,
                reply_target_message_id=str(target) if _TELEGRAM_REPLY_IDS.get() and (target := memory_reply_target(message)) else None,
                integrity_state=integrity_state,
                prior_messages=prior_messages,
                user_id=approval_user_id,
                prefetch_eligible=telegram_prefetch_eligible(message),
            )
        if requests:
            requested_approval_id = requests[-1]
    except Exception:
        logger.exception("telegram turn failed")
        reply = "Sorry, I could not complete that turn."
    finally:
        telegram_offer_draft.reset(memory_token)
        approval_scope.close()
        if progress_token is not None:
            reset_telegram_turn_progress(progress_token)
        if progress is not None:
            await progress.finish()
    from hearth_nb.approval_prompt import deliver_pending_gate_confirm
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    confirm_approval_id = requested_approval_id or (
        initial_approval_id if isinstance(reply, ApprovalReshow) else ""
    )
    pending_for_confirm = (
        gate.get_pending_by_id(chat_id, confirm_approval_id) if confirm_approval_id else None
    )
    if (
        isinstance(reply, ApprovalReshow)
        and (reply.approval_id != confirm_approval_id or pending_for_confirm is None)
    ) or (requested_approval_id and pending_for_confirm is None):
        pending_for_confirm = None
        reply = _APPROVAL_CHANGED_MESSAGE
    elif not isinstance(reply, SendApprovalReshow):
        reply = deliver_pending_gate_confirm(reply or "", pending_for_confirm)
    if not reply:
        return
    memory_offer = None
    if memory_draft is not None and memory_draft.fact is not None:
        offer_line = memory_draft.fact.offer()
        guarded = memory_draft.guarded
        if guarded is not None and reply == guarded.reply and reply.endswith("\n\n" + offer_line):
            memory_offer = guarded
        if offer_line in reply.splitlines():
            reply = "\n".join(line for line in reply.splitlines() if line != offer_line).rstrip()
    send_confirm = isinstance(reply, SendApprovalReshow) or (
        pending_for_confirm is not None
        and pending_for_confirm.action_type in BROWSER_APPROVAL_TOOLS | {"send_outbound_message"}
    )
    heard = (meta or {}).get("voice_heard_for_note")
    if isinstance(heard, str) and heard.strip():
        from hearth_nb.voice.telegram_voice import low_confidence_prefix

        reply = low_confidence_prefix(heard) + reply
    # Both chat and the local voice handlers finalize replies before delivery.
    buttons = approval_buttons_for_pending(pending_for_confirm)
    choice_turn = telegram_meeting_choice_turn.get()
    choice_ids: list[int] = []
    choice_ids_token = _MEETING_CHOICE_IDS.set(
        choice_ids if choice_turn is not None and reply == choice_turn.prompt else None
    )
    reply_metadata = {"send_confirm_approval_id": confirm_approval_id} if send_confirm else {}
    if meta.get("voice_action_reviewed") and (topic := meta.get("message_thread_id")):
        reply_metadata["message_thread_id"] = topic
    try:
        calendar_ids = await _send_recording_calendar_confirms(
            channel,
            OutboundMessage(
                channel="telegram",
                chat_id=chat_id,
                content=reply,
                buttons=buttons,
                metadata=reply_metadata,
            ),
            confirm_approval_id,
            pending=pending_for_confirm,
            user_id=approval_user_id,
        )
    except Exception:
        logger.exception("telegram turn reply send failed")
        return
    finally:
        _MEETING_CHOICE_IDS.reset(choice_ids_token)
    if memory_offer is not None and pending_for_confirm is None:
        await channel._send_memory_offer(memory_offer.origin, memory_offer.fact)
    if choice_turn is not None and choice_ids and min(choice_ids) > 0:
        choice_turn.delivered_message_ids = tuple(choice_ids)
    if (
        pending_for_confirm is not None and calendar_ids is not None
        and approval_user_id and not forwarded and not send_confirm
    ):
        mark_confirm_delivered_after_send(
            gate,
            chat_id,
            confirm_approval_id,
            user_id=approval_user_id,
            sent_text=reply,
            buttons=buttons,
            message_ids=calendar_ids,
        )


async def dispatch_inbound_once(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
) -> bool:
    """Deliver one queued inbound message. False when the bus is empty."""
    if channel.bus.inbound.empty():
        return False
    message = await channel.bus.consume_inbound()
    await deliver_turn(channel, settings, token, message)
    return True


async def serve_inbound(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
) -> None:
    while True:
        message = await channel.bus.consume_inbound()
        try:
            await deliver_turn(channel, settings, token, message)
        except Exception:
            logger.exception("telegram delivery failed")


def _resolve_telegram_token() -> str:
    from hearth_nb.cutover import assert_resolved_source_allowed
    from hearth_nb.telegram_token_source import (
        TokenSourceKind,
        explicit_token_file_needs_getme_proof,
        load_token_for_source,
        resolve_nb_telegram_token_source,
    )

    ref = resolve_nb_telegram_token_source()
    if ref is None:
        from hearth_nb.cutover import MissingTelegramToken, missing_telegram_token_message

        raise MissingTelegramToken(missing_telegram_token_message())

    assert_resolved_source_allowed()
    token = load_token_for_source(ref)
    # Known test paths and arbitrary files both need the real getMe id+username
    # check. An env label is not enough to treat a file as the test token.
    if ref.kind == TokenSourceKind.TEST or explicit_token_file_needs_getme_proof(ref):
        verify_test_bot_token(token)
    return token


def start_inbound_worker(
    channel: HearthTelegramChannel,
    settings: HearthSettings,
    token: str,
    gate: ApprovalGate,
) -> asyncio.Task[None]:
    """Start the production inbound consumer: batched coordinator when batching is on."""

    async def _deliver_batched(
        message: InboundMessage,
        integrity_out: list | None,
    ) -> None:
        await deliver_turn(
            channel,
            settings,
            token,
            message,
            integrity_out=integrity_out,
        )

    coordinator = ChatTurnCoordinator(gate, deliver=_deliver_batched) if message_batching_enabled() else None
    if (lane := active_scheduler(getattr(settings, "data_dir", None))) is not None:
        lane.queued = lambda: (
            not channel.bus.inbound.empty() or bool(coordinator and coordinator.busy)
            or any(not worker.done() for worker in channel._inbound_workers.values())
        )
    if coordinator is not None:
        return asyncio.create_task(
            serve_inbound_batched(channel.bus.consume_inbound, coordinator)
        )
    return asyncio.create_task(serve_inbound(channel, settings, token))


async def run_telegram_bot() -> None:
    from hearth_nb.connection_scopes import publish_runtime
    token = _resolve_telegram_token()
    install_log_redaction(token)
    logging.basicConfig(level=os.environ.get("HEARTH_LOG_LEVEL", "INFO"))
    install_log_redaction(token)
    settings = load_settings()
    if nb_browser_actions_enabled():
        from hearth_nb.browser.profile import cleanup_stale_browser_profiles
        with contextlib.suppress(OSError):
            cleanup_stale_browser_profiles()
    channel = build_telegram_channel(settings, token)

    async def _telegram_deliver(chat_id: str, body: str) -> None:
        await channel.send(
            OutboundMessage(channel="telegram", chat_id=str(chat_id), content=body), proactive=True
        )

    reminders = await ensure_reminder_delivery(
        settings, _telegram_deliver, **_goal_delivery_kwargs(channel)
    )
    backup_cron_started = False
    from hearth_nb.store.backup import nb_backup_enabled

    if nb_backup_enabled():
        from hearth_nb.backup_schedule import start_backup_cron

        await start_backup_cron(settings)
        backup_cron_started = True
    briefing = get_briefing_service(settings, reminder_service=reminders)
    if briefing is not None:
        briefing._deliver = lambda chat_id, body: send_telegram_briefing(channel, chat_id, body)  # noqa: SLF001
        await briefing.start()
    from hearth_nb.skills.routines import start_routine_cron, stop_routine_cron

    await start_routine_cron(settings, _telegram_deliver)
    from hearth_nb import mac_checks

    mac_checks_task = asyncio.create_task(mac_checks.run_loop(settings)) if mac_checks.enabled() else None
    if channel.supports_streaming or channel.config.streaming:
        raise RuntimeError("telegram streaming must stay off until after finalize")
    gate = approval_gate_for(settings)

    worker = None
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        asyncio.create_task(channel.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)
    try:
        async with serve_idle_background(settings):
            worker = start_inbound_worker(channel, settings, token, gate)
            publish_runtime()
            await channel.start()
    finally:
        if worker is not None:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        with contextlib.suppress(Exception):
            await channel.stop()
        if backup_cron_started:
            from hearth_nb.backup_schedule import stop_backup_cron

            await stop_backup_cron()
        if mac_checks_task is not None:
            mac_checks_task.cancel()
        await stop_routine_cron()
        await stop_briefing_cron()
        await stop_reminder_cron()


def main() -> None:
    from hearth_nb.cutover import MissingTelegramToken

    try:
        asyncio.run(run_telegram_bot())
    except MissingTelegramToken as exc:
        # Same non-crash exit as `python -m hearth_nb telegram`.
        print(str(exc), file=sys.stderr)
        raise SystemExit(0) from exc

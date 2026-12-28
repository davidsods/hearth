"""Review a Telegram voice request before handing it to a normal chat turn."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from nanobot.bus.events import InboundMessage

from hearth_nb.approvals import parse_bound_confirmation
from hearth_nb.approvals_store import TELEGRAM_VOICE_REVIEW_ACTION, ApprovalsStore
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.voice.local_action import restricted_action_text
from hearth_nb.voice.telegram_voice import VOICE_CREDENTIAL_REPLY, make_voice_download_dir, voice_oversize, voice_temp_cleanup

if TYPE_CHECKING:
    from telegram import Bot

    from hearth_nb.app import HearthSettings

VOICE_REVIEW = re.compile(r"(confirm|cancel) voice ([A-Za-z0-9_-]{32})", re.IGNORECASE)
_SAVE_AUDIO = re.compile(r"(?:please )?(?:save|keep) (?:this|the) (?:voice note|audio|recording)[.!]?", re.I)
# Only plain words and a final period qualify for immediate search. Treat
# conjunctions as ambiguous even when they could be part of the search topic.
_PUBLIC_SEARCH = re.compile(r"(?:please )?(?:search (?:the web|online) for|google) +([^\W_]+(?: +[^\W_]+)*)\.?", re.I)
_CLAUSE_MARKER = re.compile(
    r"\b(?:and|or|nor|but|yet|so|for|then|also|plus|next|finally|afterwards?|meanwhile|however|otherwise"
    r"|before|after|while|when|whenever|since|until|because|as|if|unless|although|though|whereas|once)\b",
    re.I,
)
# Whisper often drops conjunctions and punctuation, so an action cue anywhere in
# the search tail also sends the request to voice confirmation.
_ACTION_CUE = re.compile(
    r"\b(?:remind|send|text|email|message|reply|create|add|schedule|book|delete|cancel|save|write|note|call)\b",
    re.I,
)
_AUDIO_SUFFIXES = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}
_MAX_REVIEW_CHARS = 1500
_REVIEW_TTL_SECONDS = 300
_RESTRICTED_REPLY = (
    "I kept this voice request local because it contains a lookup or sharing restriction. "
    "I did not run it. Type the request instead if you want me to do it in this chat."
)


def voice_audio_suffix(filename: str | None, *, audio: bool) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix in _AUDIO_SUFFIXES:
        return suffix
    return ".audio" if audio else ".ogg"


def voice_save_requested(transcript: str, caption: str) -> bool:
    return bool(_SAVE_AUDIO.fullmatch(transcript) or _SAVE_AUDIO.fullmatch(caption.strip()))


def _receipt(text: str, *, limit: int = 240) -> str:
    snippet = text if len(text) <= limit else text[:limit].rstrip() + "…"
    longest = max(map(len, re.findall(r"`+", snippet)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"Transcript\n{fence}\n{snippet}\n{fence}\n\n"


def _review_scope(chat_id: str, sender: str, topic: object) -> str:
    return f"telegram-voice:{chat_id}:{sender}:{topic or 0}"


async def process_voice_request(settings: HearthSettings, message: InboundMessage, sender: str) -> str:
    """Run a bounded lookup or stage the complete transcript for review."""
    text, meta = message.content, message.metadata
    if redact_credentials(text) != text:
        return VOICE_CREDENTIAL_REPLY
    receipt = _receipt(text)
    if not sender or meta.get("telegram_forwarded"):
        return receipt + "Send a voice note directly from your account to request an action."
    if meta.get("telegram_private_chat") is not True:
        return receipt + "Voice actions are only available in a private chat."
    if parse_bound_confirmation(text) is not None or VOICE_REVIEW.fullmatch(text) or text.startswith("/"):
        return receipt + "Please use a text message or the approval button to confirm an action."
    local_action = None
    if not meta.get("voice_save_file_id") and meta.get("voice_web_restricted") is not False:
        if meta.get("voice_web_restricted") is True and meta.get("voice_transcript_unchanged") is True:
            local_action = restricted_action_text(text)
        if local_action is None:
            return receipt + _RESTRICTED_REPLY
    if (
        not meta.get("voice_save_file_id")
        and meta.get("voice_web_restricted") is False
        and meta.get("voice_transcript_unchanged") is True
        and (search := _PUBLIC_SEARCH.fullmatch(text))
        and not _CLAUSE_MARKER.search(search[1])
        and not _ACTION_CUE.search(search[1])
    ):
        from hearth_nb import tracing
        from hearth_nb.research_turn import _urls_from_search_body
        from hearth_nb.tools.web import SearchWebTool
        from hearth_nb.web_citations import format_sources_block

        with tracing.turn_trace(
            settings, source="hearth-nb", channel="telegram", chat_id=message.chat_id, user_message=text,
        ) as trace:
            result = await SearchWebTool().execute(search[1])
            trace.tools_invoked = ["search_web"]
            body = str(result).split("\nContent from ", 1)[0]
            sources = format_sources_block(_urls_from_search_body(body))
            trace.final_reply = reply = receipt + (sources or body)
        return reply
    if len(text) > _MAX_REVIEW_CHARS:
        return receipt + "That transcript is too long to review in one message. Send a shorter recording."
    # The review lives in a sender/topic-specific scope and cannot replace an action approval.
    store = ApprovalsStore.open(settings.data_dir)
    approval_id = store.insert_pending(
        tool=TELEGRAM_VOICE_REVIEW_ACTION,
        args={"text": text, "metadata": meta},
        description="Review Telegram voice request",
        impact="outbound",
        chat_id=_review_scope(message.chat_id, sender, meta.get("message_thread_id")),
        user_id=sender,
        ttl_seconds=_REVIEW_TTL_SECONDS,
    )
    action = "save this recording locally" if meta.get("voice_save_file_id") else "run this request"
    if local_action is not None:
        action = "run this request locally"
    return _receipt(text, limit=_MAX_REVIEW_CHARS) + (
        f"To {action}, type `confirm voice {approval_id}`\n"
        f"To cancel, type `cancel voice {approval_id}`"
    )


async def review_voice_request(
    settings: HearthSettings, message: InboundMessage, sender: str, bot: Bot | None, *, action_pending: bool,
) -> InboundMessage | str | None:
    """Claim one explicit, sender-bound text review. Audio never enters the turn bus."""
    if not (review := VOICE_REVIEW.fullmatch(message.content)):
        return None
    meta = message.metadata
    if not sender or any(meta.get(key) for key in (
        "telegram_forwarded", "telegram_via_bot", "is_callback", "inbound_voice", "inbound_audio", "telegram_batched",
    )) or meta.get("telegram_private_chat") is not True:
        return "Type the confirmation in the same chat and topic as your voice note."
    approval_id = review[2]
    approve = review[1].lower() == "confirm"
    if approve and action_pending:
        return "Finish the pending action approval before confirming this voice request."
    store = ApprovalsStore.open(settings.data_dir)
    scope = _review_scope(message.chat_id, sender, meta.get("message_thread_id"))
    row = store.get_by_id(approval_id)
    if row is None or row.tool != TELEGRAM_VOICE_REVIEW_ACTION or row.chat_id != scope or row.user_id != sender:
        return "That voice review is unavailable. Send a new voice note."
    claim = store.claim_for_execution if approve else store.claim_for_deny
    status, row = claim(approval_id, chat_id=scope, user_id=sender)
    if status != "ok" or row is None:
        return "That voice review is unavailable. Send a new voice note."
    if not approve:
        return "Voice request cancelled."
    # Consume before dispatch. Retries must never repeat a reviewed request after a crash.
    if not store.mark_executed(approval_id, "Voice review consumed."):
        return "That voice review is unavailable. Send a new voice note."
    text = row.args["text"]
    if redact_credentials(text) != text:
        return VOICE_CREDENTIAL_REPLY
    original = dict(row.args["metadata"])
    if file_id := original.get("voice_save_file_id"):
        return await _save_audio(settings, bot, approval_id, file_id, original["voice_audio_suffix"])
    if original.get("voice_web_restricted") is not False:
        if original.get("voice_web_restricted") is not True or original.get("voice_transcript_unchanged") is not True:
            return "That voice review is unavailable. Send a new voice note."
        if (local_action := restricted_action_text(text)) is None:
            return _RESTRICTED_REPLY
        text = local_action
    original.pop("voice_action_request")
    original.pop("voice_heard_for_note", None)
    original["voice_action_reviewed"] = True
    return replace(message, content=text, metadata=original)


async def _save_audio(settings: HearthSettings, bot: Bot | None, approval_id: str, file_id: str, suffix: str) -> str:
    if bot is None:
        return "I couldn't save that recording."
    tmp_dir = make_voice_download_dir(settings)
    try:
        path = tmp_dir / "recording"
        telegram_file = await bot.get_file(file_id)
        await telegram_file.download_to_drive(custom_path=str(path))
        size = path.stat().st_size
        if not size or voice_oversize(None, size):
            return "I couldn't save that recording."
        dest = settings.data_dir / "kept-voice"
        dest.mkdir(mode=0o700, exist_ok=True)
        saved = dest / f"{approval_id}{suffix}"
        path.replace(saved)
        return f"Recording saved locally as {saved.name}."
    except Exception:
        return "I couldn't save that recording."
    finally:
        voice_temp_cleanup(tmp_dir)

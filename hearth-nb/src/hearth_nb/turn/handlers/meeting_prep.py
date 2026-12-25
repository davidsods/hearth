"""HEA-233: deterministic meeting prep before the agent loop."""

from __future__ import annotations

import re
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from time import monotonic

from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.flags import flag_env_value
from hearth_nb.meeting_prep import (
    TOOL_NAME,
    MeetingPrepChoices,
    nb_meeting_prep_enabled,
    prepare_meeting,
    user_message_requests_meeting_prep,
)
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload

_CHOICE = re.compile(r"(?:option\s+|#)?([0-9]{1,9})[.!]?", re.IGNORECASE)
_CHOICE_TTL_SECONDS = 300
_MAX_PENDING = 128
CHOICE_DELIVERY_FLAG = "HEARTH_NB_MEETING_CHOICE_DELIVERY_ENABLED"
_ChoiceKey = tuple[Path, str, str, str]
_CHOICE_INVITATION = "Reply with its number."
_turn_tokens = count()


@dataclass
class DirectMeetingPosition:
    turn_token: int
    delivered: bool = False

    def complete(self, reply: str) -> None:
        self.delivered = _CHOICE_INVITATION in reply


_direct_positions: OrderedDict[tuple[Path, str, str], DirectMeetingPosition] = OrderedDict()


@dataclass
class TelegramMeetingChoiceTurn:
    """Share a choice prompt and its delivery receipt with the Telegram adapter."""

    reply_to_message_id: int | None
    prompt: str | None = None
    delivered_message_ids: tuple[int, ...] = ()


telegram_meeting_choice_turn: ContextVar[TelegramMeetingChoiceTurn | None] = ContextVar(
    "telegram_meeting_choice_turn", default=None,
)


def begin_direct_meeting_turn(
    data_dir: Path, channel: str, chat_id: str,
) -> tuple[DirectMeetingPosition, DirectMeetingPosition | None] | None:
    """Record direct turn order before shortcuts can bypass the handler."""
    if channel == "telegram":
        return None
    key = data_dir, channel, chat_id
    previous = _direct_positions.pop(key, None)
    if not nb_meeting_prep_enabled() or not flag_env_value(CHOICE_DELIVERY_FLAG):
        return None
    position = DirectMeetingPosition(next(_turn_tokens))
    _direct_positions[key] = position
    if len(_direct_positions) > _MAX_PENDING:
        _direct_positions.popitem(last=False)
    return position, previous


@dataclass(frozen=True)
class _PendingChoice:
    turn_token: int
    expires_at: float
    choices: MeetingPrepChoices
    telegram_reply_id: int | None
    user_text: str
    prompt: str
    previous_message: str | None
    direct_position: DirectMeetingPosition | None
    telegram_turn: TelegramMeetingChoiceTurn | None


def _telegram_message_id(ctx: TurnContext) -> int | None:
    raw = ctx.source_message_id or ""
    if ctx.trace_channel == "telegram" and re.fullmatch(r"[1-9][0-9]{0,18}", raw):
        return int(raw)
    return None


class MeetingPrepHandler:
    name = "meeting_prep_early"

    def __init__(self) -> None:
        self._pending: dict[_ChoiceKey, _PendingChoice] = {}

    @staticmethod
    def _key(ctx: TurnContext) -> _ChoiceKey | None:
        user_id = ctx.user_id or ""
        if not user_id.strip():
            return None
        if ctx.trace_channel == "telegram":
            from hearth_nb.channels.telegram import _attributable_user_id

            user_id = _attributable_user_id(user_id)
        if not user_id:
            return None
        return ctx.settings.data_dir, ctx.trace_channel, ctx.chat_id, user_id

    def _choices_for(self, ctx: TurnContext) -> _PendingChoice | None:
        key = self._key(ctx)
        pending = self._pending.get(key) if key is not None else None
        if key is None or pending is None or pending.expires_at <= monotonic():
            return None
        if ctx.trace_channel == "telegram":
            if flag_env_value(CHOICE_DELIVERY_FLAG):
                turn = telegram_meeting_choice_turn.get()
                delivered = pending.telegram_turn
                if turn is None or delivered is None or not delivered.delivered_message_ids:
                    return None
                target = turn.reply_to_message_id
                if target is not None:
                    if type(target) is int and target in delivered.delivered_message_ids:
                        return pending
                # Preserve immediate number-only replies using the real final chunk ID.
                elif _telegram_message_id(ctx) == delivered.delivered_message_ids[-1] + 1:
                    return pending
            elif (
                pending.telegram_reply_id is not None
                and pending.telegram_reply_id == _telegram_message_id(ctx)
            ):
                return pending
        elif (turn := ctx.handler_notes.get("meeting_choice_turn")) is not None:
            position, previous = turn
            if (
                previous is not None
                and previous.delivered
                and pending.direct_position is previous
                and _direct_positions.get(key[:3]) is position
            ):
                return pending
        elif pending.direct_position is not None:
            return None
        elif ctx.history is not None:
            latest = ctx.history.messages(ctx.settings.ollama_num_ctx)
            previous_message = latest[-3]["content"] if len(latest) > 2 else None
            if (
                len(latest) >= 2
                and previous_message == pending.previous_message
                and latest[-2] == {"role": "user", "content": pending.user_text}
                and page_plaintext_from_tool_payload(latest[-1]["content"]) == pending.prompt
            ):
                return pending
        return None

    def _remember_choices(
        self,
        ctx: TurnContext,
        key: _ChoiceKey,
        turn_token: int,
        choices: MeetingPrepChoices,
        reply: str,
        expires_at: float,
    ) -> None:
        message_id = _telegram_message_id(ctx)
        telegram_reply_id = None
        previous_message = None
        turn = ctx.handler_notes.get("meeting_choice_turn")
        direct_position = turn[0] if turn is not None else None
        telegram_turn = telegram_meeting_choice_turn.get() if message_id is not None else None
        if telegram_turn is not None:
            telegram_turn.prompt = reply
        elif message_id is not None:
            from nanobot.channels.telegram import runtime as telegram_runtime

            # Keep the legacy prediction when receipt tracking is disabled.
            chunks = telegram_runtime._split_telegram_markdown(reply, telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN)
            telegram_reply_id = message_id + len(chunks) + 1
        elif ctx.history is not None:
            latest = ctx.history.messages(ctx.settings.ollama_num_ctx)
            previous_message = latest[-1]["content"] if latest else None
        if len(self._pending) >= _MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))
        self._pending[key] = _PendingChoice(
            turn_token=turn_token,
            expires_at=expires_at,
            choices=choices,
            telegram_reply_id=telegram_reply_id,
            user_text=redact_secrets(ctx.user_text),
            prompt=page_plaintext_from_tool_payload(redact_secrets(reply)),
            previous_message=previous_message,
            direct_position=direct_position,
            telegram_turn=telegram_turn,
        )

    def match(self, ctx: TurnContext) -> bool:
        if not nb_meeting_prep_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_requests_meeting_prep(ctx.user_text) or (
            _CHOICE.fullmatch(ctx.user_text.strip()) is not None and self._choices_for(ctx) is not None
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        if not self.match(ctx):
            return None
        key = self._key(ctx)
        turn = ctx.handler_notes.get("meeting_choice_turn")
        direct_position = turn[0] if turn is not None else None
        turn_token = direct_position.turn_token if direct_position is not None else next(_turn_tokens)
        data_dir = ctx.settings.data_dir
        has_position = _telegram_message_id(ctx) is not None or (
            ctx.trace_channel != "telegram"
            and (ctx.history is not None or "meeting_choice_turn" in ctx.handler_notes)
        )
        if ctx.trace_channel == "telegram" and flag_env_value(CHOICE_DELIVERY_FLAG):
            has_position = has_position and telegram_meeting_choice_turn.get() is not None
        remember = None
        selection = _CHOICE.fullmatch(ctx.user_text.strip())
        if selection is not None:
            pending = self._choices_for(ctx)
            if pending is None or key is None:
                return None
            choices = pending.choices
            self._pending.pop(key, None)
            number = int(selection[1])
            if 1 <= number <= len(choices.events):
                reply = choices.brief(number, data_dir=data_dir)
            else:
                reply = f"Please pick a number from 1 to {len(choices.events)}.\n{choices.prompt()}"
                remember = choices, pending.expires_at
        else:
            result = prepare_meeting(ctx.user_text, data_dir=data_dir)
            allow_selection = False
            if key is not None:
                current = self._pending.get(key)
                superseded = (current is not None and current.turn_token > turn_token) or (
                    direct_position is not None and _direct_positions.get(key[:3]) is not direct_position
                )
                if not superseded:
                    self._pending.pop(key, None)
                    allow_selection = has_position
            if isinstance(result, MeetingPrepChoices):
                reply = result.prompt(allow_selection=allow_selection)
                if allow_selection:
                    remember = result, monotonic() + _CHOICE_TTL_SECONDS
            else:
                reply = result
        reply = redact_secrets(reply)
        finalized = remember is not None and ctx.trace_channel == "telegram"
        if finalized:
            # Count the finalized text that Telegram will split.
            reply = finalize_turn_reply(
                ctx.user_text,
                reply,
                tool_results=ctx.state.tool_results,
                page_observations=ctx.state.page_observations,
                memory=ctx.state.memory,
                pattern_saved=ctx.state.pattern_saved,
            )
        if remember is not None and key is not None and _CHOICE_INVITATION in reply:
            choices, expires_at = remember
            self._remember_choices(ctx, key, turn_token, choices, reply, expires_at)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(TOOL_NAME, result=reply)
        return HandlerResult(
            reply=reply,
            run_finalize_reply=not finalized,
            carry_untrusted=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )

"""Hermetic eval turns through the nb Telegram inbound path (HEA-213)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, AsyncIterator, Iterator

_EVAL_TG_CHAT_ID = 111_111_111
_EVAL_TG_TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"


@contextmanager
def _eval_telegram_home(work_dir: Any) -> Iterator[None]:
    """Install a fake test-bot token under a throwaway HOME."""
    from hearth_nb import test_bot_token as token_mod

    home = work_dir / "eval-tg-home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={_EVAL_TG_TOKEN}\n", encoding="utf-8")
    prev_home = os.environ.get("HOME")
    prev_bot = os.environ.get(token_mod.BOT_ENV_VAR)
    prev_allowed = os.environ.get(token_mod.ALLOWED_IDS_ENV_VAR)
    os.environ["HOME"] = str(home)
    os.environ.pop(token_mod.BOT_ENV_VAR, None)
    os.environ.setdefault(token_mod.ALLOWED_IDS_ENV_VAR, "111:hearth_test_davidsods_bot")
    fetch_prev = getattr(token_mod, "_fetch_get_me", None)

    def _fake_get_me(_token: str) -> dict[str, object]:
        return {"ok": True, "result": {"id": 111, "username": "hearth_test_davidsods_bot"}}

    token_mod._fetch_get_me = _fake_get_me  # type: ignore[attr-defined]
    try:
        yield
    finally:
        if fetch_prev is not None:
            token_mod._fetch_get_me = fetch_prev  # type: ignore[attr-defined]
        if prev_allowed is None:
            os.environ.pop(token_mod.ALLOWED_IDS_ENV_VAR, None)
        else:
            os.environ[token_mod.ALLOWED_IDS_ENV_VAR] = prev_allowed
        if prev_bot is None:
            os.environ.pop(token_mod.BOT_ENV_VAR, None)
        else:
            os.environ[token_mod.BOT_ENV_VAR] = prev_bot
        if prev_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = prev_home


@asynccontextmanager
async def _capturing_channel(settings: Any) -> AsyncIterator[tuple[Any, Any, list[str]]]:
    from hearth_nb.channels.telegram import build_telegram_channel

    sent: list[str] = []
    tg_settings = replace(
        settings,
        telegram_allowed_chat_ids=(_EVAL_TG_CHAT_ID,),
        telegram_allow_unrestricted=False,
    )
    channel = build_telegram_channel(tg_settings, _EVAL_TG_TOKEN)

    async def _send(message: object) -> None:
        sent.append(str(getattr(message, "content", "")))

    channel.send = _send  # type: ignore[method-assign]
    yield channel, tg_settings, sent


async def run_eval_telegram_turn(
    settings: Any,
    work_dir: Any,
    *,
    prompt: str,
    inbound_document: Any | None,
    prior_messages: list[tuple[str, str]] | None,
) -> str:
    """Deliver one eval turn via Telegram inbound handlers."""
    from hearth_nb.channels.telegram import accept_telegram_update, deliver_turn
    from hearth_nb.documents.types import InboundDocument
    from hearth_nb.why_command import why_enabled

    with _eval_telegram_home(work_dir):
        async with _capturing_channel(settings) as (channel, tg_settings, sent):
            chat_id = _EVAL_TG_CHAT_ID
            if inbound_document is not None:
                if not isinstance(inbound_document, InboundDocument):
                    raise TypeError("inbound_document must be InboundDocument")
                await channel._deliver_document_turn(  # noqa: SLF001
                    str(chat_id), prompt, inbound_document
                )
            else:

                class _Chat:
                    id = chat_id
                    type = "private"

                class _User:
                    id = chat_id
                    username = None
                    first_name = "Eval"
                    is_bot = False  # HEA-333: synthetic eval sender is the private chat owner, a human.

                class _Message:
                    message_id = 1
                    # Module constant, not the local: a class body can't read
                    # an enclosing function's local it also assigns (HEA-221).
                    chat_id = _EVAL_TG_CHAT_ID
                    chat = _Chat()
                    text = prompt

                    async def reply_text(self, text: str) -> None:
                        sent.append(text)

                message = _Message()
                update = SimpleNamespace(
                    message=message,
                    effective_message=message,
                    effective_chat=message.chat,
                    effective_user=_User(),
                )
                if prompt.split(maxsplit=1)[:1] == ["/why"] and why_enabled():
                    # Command handlers normally run before messages enter the bus.
                    await channel._hearth_on_why(update, None)  # noqa: SLF001
                    return sent[-1] if sent else ""
                await accept_telegram_update(channel, update)
                if channel.bus.inbound.empty():
                    return ""
                message = await channel.bus.consume_inbound()
                await deliver_turn(
                    channel,
                    tg_settings,
                    _EVAL_TG_TOKEN,
                    message,
                    prior_messages=prior_messages,
                )
            return sent[-1] if sent else ""

"""Hermetic eval turns through the nb Telegram inbound path (HEA-213)."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from itertools import count
from types import SimpleNamespace
from typing import Any, AsyncIterator, Iterator
from unittest.mock import AsyncMock, patch

_EVAL_TG_CHAT_ID = 111_111_111
_EVAL_TG_TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
_VOICE_MESSAGE_IDS = count(530_000)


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
async def _capturing_channel(
    settings: Any, *, outbound_message_id: int | None = None,
) -> AsyncIterator[tuple[Any, Any, list[str]]]:
    from hearth_nb.channels.telegram import build_telegram_channel

    sent: list[str] = []
    tg_settings = replace(
        settings,
        telegram_allowed_chat_ids=(_EVAL_TG_CHAT_ID,),
        telegram_allow_unrestricted=False,
    )
    channel = build_telegram_channel(tg_settings, _EVAL_TG_TOKEN)

    if outbound_message_id is None:
        async def _send(message: object, *, proactive: bool = False) -> None:
            sent.append(str(getattr(message, "content", "")))

        channel.send = _send  # type: ignore[method-assign]
    else:
        message_ids = count(outbound_message_id)

        async def _send_message(*, text: str, **_kwargs: Any) -> Any:
            sent.append(text)
            return SimpleNamespace(message_id=next(message_ids))

        channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=_send_message))
        channel._app_ready.set()

    yield channel, tg_settings, sent


class _OfflineBotApiRequest:
    """In-process Bot API transport; never opens sockets."""

    def __init__(self, sent: list[str]) -> None:
        from telegram.request import BaseRequest

        sent_texts = sent

        class _Request(BaseRequest):  # type: ignore[misc]
            @property
            def read_timeout(self) -> float | None:
                return None

            async def initialize(self) -> None:
                return None

            async def shutdown(self) -> None:
                return None

            async def do_request(
                self, url: str, method: str, request_data: Any = None, **_kwargs: Any
            ) -> tuple[int, bytes]:
                import json

                prefix = f"https://api.telegram.org/bot{_EVAL_TG_TOKEN}/"
                if not url.startswith(prefix):
                    raise AssertionError("Unexpected Bot API URL in offline Telegram eval")
                endpoint = url[len(prefix):].lower()
                params = request_data.parameters if request_data is not None else {}
                if endpoint == "getme":
                    result: Any = {
                        "id": 1,
                        "is_bot": True,
                        "first_name": "eval",
                        "username": "hearth_test_davidsods_bot",
                    }
                elif endpoint == "sendmessage":
                    sent_texts.append(str(params.get("text") or ""))
                    result = {
                        "message_id": 1,
                        "date": 0,
                        "chat": {"id": _EVAL_TG_CHAT_ID, "type": "private"},
                        "text": str(params.get("text") or ""),
                    }
                elif endpoint in {"deletemessage", "deletewebhook", "setmycommands"}:
                    result = True
                elif endpoint == "getupdates":
                    # Long polling stays parked until PTB cancels it on shutdown;
                    # the final zero-timeout cleanup request returns immediately.
                    if params.get("timeout", 0):
                        await asyncio.Event().wait()
                    result = []
                else:
                    raise AssertionError("Unexpected Bot API method in offline Telegram eval")
                return 200, json.dumps({"ok": True, "result": result}).encode("utf-8")

        self.request = _Request()


# Loop-safe locks: one asyncio.Lock per running event loop (HEA-275 review).
_EVAL_HOME_LOCKS: Any = None
_OFFLINE_START_LOCKS: Any = None


def _loop_lock(kind: str) -> Any:
    import asyncio
    import weakref

    global _EVAL_HOME_LOCKS, _OFFLINE_START_LOCKS
    if _EVAL_HOME_LOCKS is None:
        _EVAL_HOME_LOCKS = weakref.WeakKeyDictionary()
        _OFFLINE_START_LOCKS = weakref.WeakKeyDictionary()
    locks = _EVAL_HOME_LOCKS if kind == "home" else _OFFLINE_START_LOCKS
    loop = asyncio.get_running_loop()
    lock = locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        locks[loop] = lock
    return lock


def _eval_home_lock() -> Any:
    return _loop_lock("home")


def _offline_start_lock() -> Any:
    return _loop_lock("start")


async def _start_offline_application(channel: Any, sent: list[str]) -> Any:
    """Run the real Hearth and nanobot startup with an offline Bot API transport."""
    from nanobot.channels.telegram import runtime

    if channel.config.token != _EVAL_TG_TOKEN or channel.config.mode != "polling":
        raise ValueError("Offline Telegram startup requires the synthetic polling bot")

    # Swap only the request factory. Handler registration, ordering, Application
    # startup, and the polling updater all stay on their actual code paths.
    # The context keeps unrelated tasks on the original transport.
    offline = ContextVar("offline_telegram_startup", default=False)
    async with _offline_start_lock():
        original_request = runtime.HTTPXRequest

        def _request(*args: Any, **kwargs: Any) -> Any:
            if offline.get():
                return _OfflineBotApiRequest(sent).request
            return original_request(*args, **kwargs)

        token = offline.set(True)
        runtime.HTTPXRequest = _request  # type: ignore[assignment]
        try:
            await type(channel)._start_app(channel)
        finally:
            runtime.HTTPXRequest = original_request  # type: ignore[assignment]
            offline.reset(token)
    return channel._app


async def _dispatch_registered_command(channel: Any, prompt: str, sent: list[str]) -> str:
    """Deliver a command update through the channel's registered PTB handlers."""
    from telegram import Update

    try:
        app = await _start_offline_application(channel, sent)
    except BaseException:
        # Startup failed partway (e.g. registration raised): still shut the app down.
        partial = getattr(channel, "_app", None)
        if partial is not None:
            await _shutdown_app(partial)
        raise
    if app is None:
        return ""
    command = prompt.split(maxsplit=1)[0]
    message = {
        "message_id": 1,
        "date": 1700000000,
        "chat": {"id": _EVAL_TG_CHAT_ID, "type": "private"},
        "from": {"id": _EVAL_TG_CHAT_ID, "is_bot": False, "first_name": "Eval"},
        "text": prompt,
        "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}],
    }
    before = len(sent)
    try:
        await app.process_update(Update.de_json({"update_id": 1, "message": message}, app.bot))
    finally:
        await _shutdown_app(app)
    return sent[-1] if len(sent) > before else ""


async def _shutdown_app(app: Any) -> None:
    if app.updater is not None and app.updater.running:
        await app.updater.stop()
    if app.running:
        await app.stop()
    await app.shutdown()

async def run_eval_telegram_turn(
    settings: Any,
    work_dir: Any,
    *,
    prompt: str,
    inbound_document: Any | None,
    prior_messages: list[tuple[str, str]] | None,
    message_fixture: Mapping[str, int] | None = None,
) -> str:
    """Deliver one eval turn via Telegram inbound handlers."""
    from hearth_nb.channels.telegram import accept_telegram_update, deliver_turn
    from hearth_nb.documents.types import InboundDocument
    from hearth_nb.why_command import why_enabled

    fixture = message_fixture or {}
    # HEA-275: the HOME / token-lookup swap is process-global, so overlapping
    # eval Telegram turns must not interleave their save/restore.
    async with _eval_home_lock():
        with _eval_telegram_home(work_dir):
            async with _capturing_channel(
                settings, outbound_message_id=fixture.get("outbound_message_id"),
            ) as (channel, tg_settings, sent):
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
                        message_id = fixture.get("message_id", 1)
                        # Module constant, not the local: a class body can't read
                        # an enclosing function's local it also assigns (HEA-221).
                        chat_id = _EVAL_TG_CHAT_ID
                        chat = _Chat()
                        text = prompt

                        async def reply_text(self, text: str) -> None:
                            sent.append(text)

                    message = _Message()
                    if (reply_to_id := fixture.get("reply_to_message_id")) is not None:
                        message.reply_to_message = SimpleNamespace(chat_id=chat_id, message_id=reply_to_id)
                    update = SimpleNamespace(
                        message=message,
                        effective_message=message,
                        effective_chat=message.chat,
                        effective_user=_User(),
                    )
                    if prompt.split(maxsplit=1)[:1] == ["/why"] and why_enabled():
                        # HEA-275: dispatch through the production PTB command
                        # registration (HearthTelegramChannel._start_app adds
                        # CommandHandler("why", ...)), so a removed or miswired
                        # registration fails the /why cases instead of passing.
                        return await _dispatch_registered_command(channel, prompt, sent)
                    if voice_fixture := fixture.get("voice"):
                        try:
                            return await _run_voice_fixture(
                                channel, tg_settings, update, voice_fixture, sent, prior_messages,
                            )
                        finally:
                            if voice_fixture.get("expect_pending_reminder_review"):
                                from hearth_nb.reminders.runtime import stop_reminder_cron

                                await stop_reminder_cron()  # each run gets its own reminders and timers
                    await accept_telegram_update(channel, update)
                    if channel.bus.inbound.empty():
                        return sent[-1] if sent else ""
                    message = await channel.bus.consume_inbound()
                    await deliver_turn(
                        channel,
                        tg_settings,
                        _EVAL_TG_TOKEN,
                        message,
                        prior_messages=prior_messages,
                    )
                return sent[-1] if sent else ""


async def _run_voice_fixture(channel, settings, update, fixture, sent, prior_messages) -> str:
    from pathlib import Path

    from hearth_nb.channels.telegram import accept_telegram_update, deliver_turn
    from hearth_nb.voice.transcribe import TranscriptionResult, VoiceConversionFailed
    from hearth_nb_dev.eval.voice_eval import resolve_voice_fixture_path

    audio = resolve_voice_fixture_path(fixture["path"]).read_bytes()
    audio = audio[:32] if fixture.get("corrupt") else audio
    downloaded: list[Path] = []

    async def download_to_drive(*, custom_path: str) -> None:
        path = Path(custom_path)
        path.write_bytes(audio)
        downloaded.append(path)

    async def transcribe_file(path: Path) -> TranscriptionResult:
        assert path.read_bytes() == audio
        if fixture.get("corrupt"):
            raise VoiceConversionFailed("synthetic unreadable audio")
        return TranscriptionResult(fixture["transcript"], 0.99)

    update.message.text = None
    update.message.message_id = next(_VOICE_MESSAGE_IDS)
    media = SimpleNamespace(file_id="eval-voice", duration=2, file_size=len(audio), file_name="sample.ogg")
    media_kind = "audio" if fixture.get("audio") else "voice"
    setattr(update.message, media_kind, media)
    channel._app = channel._app or SimpleNamespace(bot=SimpleNamespace())
    channel._app.bot.get_file = get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=download_to_drive))
    engine = SimpleNamespace(transcribe_file=transcribe_file)
    with patch("hearth_nb.voice.telegram_voice.resolve_voice_transcriber", return_value=engine):
        await accept_telegram_update(channel, update)
    get_file.assert_awaited_once_with("eval-voice")
    assert downloaded and all(not path.parent.exists() for path in downloaded)
    if not channel.bus.inbound.empty():
        # Search results are fixtures. Skip DNS for egress-audit labels and tokenizer vocabulary downloads.
        with patch("hearth_nb.egress_policy._resolve_host_ips", return_value=frozenset()), patch(
            "nanobot.utils.token_encoding.warmup_token_encoding"
        ):
            message = await channel.bus.consume_inbound()
            await deliver_turn(channel, settings, _EVAL_TG_TOKEN, message, prior_messages=prior_messages)
            if fixture.get("expect_pending_reminder_review"):
                from hearth_nb.approvals_store import TELEGRAM_VOICE_REVIEW_ACTION, ApprovalsStore
                from hearth_nb.reminders.runtime import get_reminder_service

                chat_id = str(_EVAL_TG_CHAT_ID)
                review = ApprovalsStore.open(settings.data_dir).get_latest_pending(
                    f"telegram-voice:{chat_id}:{chat_id}:0", chat_id,
                )
                assert review is not None and review.tool == TELEGRAM_VOICE_REVIEW_ACTION
                assert review.args["text"] == fixture["transcript"]
                service = get_reminder_service(settings)
                assert service is not None and not service.store.list_for_chat(chat_id)
            if fixture.get("confirm"):
                review = re.search(r"confirm voice [\w-]{32}", sent[-1] if sent else "")
                assert review, "Missing voice review prompt"
                delattr(update.message, media_kind)
                update.message.text = review[0]
                update.message.message_id += 1
                await accept_telegram_update(channel, update)
                await deliver_turn(channel, settings, _EVAL_TG_TOKEN, channel.bus.inbound.get_nowait())
                if fixture.get("fire_reminder"):
                    jobs = service._cron.list_jobs()
                    assert len(jobs) == len(service.store.list_for_chat(chat_id)) == 1
                    assert await service._cron.run_job(jobs[0].id, force=True)
                return "\n\n".join(sent)
    return sent[-1] if sent else ""


async def run_word_save_scenario(settings, prompt, fixture, *, preview_id, recorded_draft=None) -> str:
    """Drive a preview and its reply through the same Telegram inbound path as chat."""
    import json
    from contextlib import nullcontext
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from docx import Document

    from hearth_nb.channels.telegram import accept_telegram_update, deliver_turn
    from hearth_nb.documents.draft_turn import WORD_SAVE_FLAG

    async with _eval_home_lock():
        with TemporaryDirectory(prefix="hearth-word-eval-") as directory, patch.dict(
            os.environ, {
                "HOME": directory, WORD_SAVE_FLAG: "1", "HEARTH_NB_TELEGRAM_PAIRING": "0",
                "HEARTH_NB_CREATE_DOCUMENT_ENABLED": "0",
                "HEARTH_WEB_RESEARCH_ENABLED": "0", "HEARTH_NB_RESEARCH_ENABLED": "0",
            },
        ):
            folder = Path(directory).resolve() / "Documents"
            folder.mkdir()
            existing = folder / fixture["existing"]
            existing.write_bytes(b"existing synthetic file")
            destination = folder / fixture["destination"]
            chat = SimpleNamespace(id=_EVAL_TG_CHAT_ID, type="private")
            user = SimpleNamespace(id=chat.id, is_bot=False, username=None, first_name="Eval")

            async with _capturing_channel(
                replace(settings, data_dir=folder.parent / "data"), outbound_message_id=preview_id,
            ) as (channel, tg_settings, sent):
                async def inbound(text, message_id, reply_to=None):
                    message = SimpleNamespace(
                        text=text, message_id=message_id, chat_id=chat.id, chat=chat,
                        from_user=user, reply_to_message=reply_to,
                    )
                    update = SimpleNamespace(
                        message=message, effective_message=message, effective_chat=chat, effective_user=user,
                    )
                    await accept_telegram_update(channel, update)
                    await deliver_turn(channel, tg_settings, _EVAL_TG_TOKEN, channel.bus.inbound.get_nowait())

                transport = patch("http.client.HTTPConnection") if recorded_draft is not None else nullcontext()
                with transport as connection:
                    if connection is not None:
                        payload = json.dumps({"message": {"content": recorded_draft}}).encode()
                        connection.return_value.getresponse.return_value = SimpleNamespace(
                            status=200, read=lambda _: payload,
                        )
                    await inbound(prompt, 1)
                assert sent, "Telegram did not deliver a Word preview"
                preview = sent[-1]
                assert f"Word document: {fixture['title']}" in preview, preview
                assert f"Save to {destination}" in preview, preview
                for heading in fixture["headings"]:
                    assert f"• {heading}" in preview, preview
                assert list(folder.iterdir()) == [existing], "A file appeared before confirmation"

                await inbound("Yes", preview_id + 1, SimpleNamespace(chat_id=chat.id, message_id=preview_id, text=preview))
                assert sent[-1] == f"Saved the Word document to {destination}."
                assert set(folder.iterdir()) == {existing, destination}
                assert existing.read_bytes() == b"existing synthetic file"
                saved = Document(destination)
                assert saved.core_properties.title == fixture["title"]
                assert [(p.style.name, p.text) for p in saved.paragraphs if p.style.name == "Title"] == [
                    ("Title", fixture["title"]),
                ]
                assert [p.text for p in saved.paragraphs if p.style.name.startswith("Heading")] == fixture["headings"]
                assert [p.text for p in saved.paragraphs if p.style.name == "List Bullet"] == fixture["bullets"]
                (table,) = saved.tables
                assert [[cell.text for cell in row.cells] for row in table.rows] == fixture["table"]
    return "Telegram confirmed the exact Word path and saved the formatted document beside the existing file."

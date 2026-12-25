"""Run the Telegram memory flow with synthetic updates, bot receipts and local model output."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nanobot.providers.base import LLMResponse
from telegram.error import BadRequest

from hearth_nb import research_ollama, settings
from hearth_nb.app import HearthOllamaProvider, HearthSettings
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_batching import merge_inbound_messages
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.photos import pipeline as photos
from hearth_nb.photos.prompt import render_image_text_message
from hearth_nb.store.db import drop_hearth_db_handle

OFFER = "Want me to remember that"


class TelegramMemoryFixture:
    def __init__(self, config: HearthSettings, candidates: dict) -> None:
        self.config = config
        self.candidates = candidates
        self.classifier_inputs: list[dict] = []
        self.provider_messages: list[list[dict]] = []
        self.messages: dict[int, list[tuple[int, str]]] = defaultdict(list)
        self.ids: dict[int, int] = defaultdict(int)
        self.offer_receipt = "delivered"
        self.memory = hearth_db_store(config.data_dir)
        self.channel = telegram.HearthTelegramChannel(
            telegram.TelegramConfig(rich_messages=False), telegram.MessageBus(), config,
        )
        self.channel._app = SimpleNamespace(bot=SimpleNamespace(
            send_message=self._send_message,
            get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=self._download)),
        ))
        self.channel._app_ready.set()

    async def classify(self, _settings, *, user, model_cls, **_kwargs):
        data = json.loads(user)
        self.classifier_inputs.append(data)
        candidate = self.candidates.get(data["message"], {})
        if candidate is None:
            return None
        fields = {"key": "", "value": "", "health_or_medication": False, "duplicate": False, **candidate}
        if matching := fields.pop("matching_saved", None):
            fields["duplicate"] = matching in data["saved_or_declined"]
        return model_cls.model_validate(fields)

    async def _send_message(self, *, chat_id, text, **_kwargs):
        if OFFER in text and self.offer_receipt == "failed":
            raise BadRequest("Synthetic send rejection")
        self.ids[chat_id] += 1
        message_id = self.ids[chat_id]
        self.messages[chat_id].append((message_id, text))
        if OFFER in text and self.offer_receipt == "missing-id":
            return SimpleNamespace()
        return SimpleNamespace(message_id=message_id)

    @staticmethod
    async def _download(*, custom_path):
        Path(custom_path).write_text("Synthetic attachment contents.")

    def offer_id(self, chat_id=42) -> int:
        return next(message_id for message_id, text in reversed(self.messages[chat_id]) if OFFER in text)

    def saved(self) -> dict[str, str]:
        return {fact.key: fact.value for fact in self.memory.list_preferences()}

    async def say(
        self, text: str, *, chat_id=42, sender_id=None, target=None, caption=None,
        forwarded=False, chat_type="private", intervening=False, merge=False,
    ) -> str:
        if intervening:
            await self._send_message(chat_id=chat_id, text="Synthetic intervening Telegram message.")
        self.ids[chat_id] += 1
        chat = SimpleNamespace(id=chat_id, type=chat_type)
        sender = SimpleNamespace(id=chat_id if sender_id is None else sender_id, is_bot=False)
        fields = dict(chat=chat, chat_id=chat_id, from_user=sender, message_id=self.ids[chat_id])
        if target is not None:
            fields["reply_to_message"] = SimpleNamespace(chat_id=chat_id, message_id=target, text="Synthetic quote")
        if forwarded:
            fields["forward_origin"] = SimpleNamespace()
        if caption == "photo":
            fields.update(caption=text, photo=[SimpleNamespace(file_id="synthetic-photo", file_size=24)])
        elif caption in {"file", "image-document"}:
            file_name, mime_type = ("fixture.png", "image/png") if caption == "image-document" else ("fixture.txt", "text/plain")
            fields.update(caption=text, document=SimpleNamespace(
                file_id="synthetic-file", file_name=file_name, mime_type=mime_type, file_size=24,
            ))
        else:
            fields["text"] = text
        start = len(self.messages[chat_id])
        await self.channel._process_message_update(SimpleNamespace(message=SimpleNamespace(**fields), effective_user=sender))
        if not self.channel.bus.inbound.empty():
            inbound = await self.channel.bus.consume_inbound()
            if merge:
                inbound = merge_inbound_messages([inbound])
            await telegram.deliver_turn(self.channel, self.config, "", inbound)
        return "\n".join(content for _, content in self.messages[chat_id][start:])


@contextmanager
def telegram_memory_fixture(data_dir: Path, candidates: dict):
    db_path = data_dir / "nb" / "hearth.db"
    cfg = settings.get_settings().model_copy(update={"hearth_db": str(db_path), "data_dir": data_dir})
    config = HearthSettings(
        "http://127.0.0.1:1/v1", "synthetic", 4096, "", "0s", False, None, data_dir,
        tracing_enabled=False, telegram_allowed_chat_ids=(42, 43, -42),
        intent_router_mode="deterministic", document_qa_enabled=True,
    )

    async def respond(_provider, messages, **_kwargs):
        fixture.provider_messages.append(messages)
        return LLMResponse(content="Thanks for telling me.", finish_reason="stop")

    with (
        patch.object(settings, "get_settings", return_value=cfg),
        patch.object(HearthOllamaProvider, "chat", respond),
        patch.object(HearthOllamaProvider, "chat_stream", respond),
        patch.object(telegram, "ensure_reminder_delivery", AsyncMock()),
        patch.object(telegram, "remember_token_for_traces"),
        patch.object(telegram, "nb_telegram_progress_enabled", return_value=False),
        patch.object(photos, "prepare_photo_turn", AsyncMock(return_value=(
            render_image_text_message(excerpt="Synthetic image contents."), None,
        ))),
    ):
        fixture = TelegramMemoryFixture(config, candidates)
        try:
            with patch.object(research_ollama, "ollama_json_chat", fixture.classify):
                yield fixture
        finally:
            drop_hearth_db_handle(db_path)


async def run_telegram_memory_fixture(data_dir: Path, fixture: dict) -> str:
    with telegram_memory_fixture(data_dir, fixture.get("candidates", {})) as chat:
        for key, value in fixture.get("seed_preferences", {}).items():
            chat.memory.set_preference(key, value)
        for turn in fixture["turns"]:
            target = turn.get("target")
            reply = await chat.say(
                turn["text"], target=chat.offer_id() if target == "offer" else target,
                caption=turn.get("caption"),
            )
            assert all(text in reply for text in turn.get("contains", [])), reply
            assert all(text not in reply for text in turn.get("excludes", [])), reply
            assert chat.saved() == turn.get("saved", {}), chat.saved()
            if marker := turn.get("unrouted"):
                assert all(marker not in str(messages) for messages in chat.provider_messages)
    return "Synthetic Telegram conversation passed."

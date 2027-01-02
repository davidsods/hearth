"""Verify a slide deck is written only after Telegram delivers its approval."""

import asyncio
from itertools import count
from types import SimpleNamespace

import pytest
from pptx import Presentation

from hearth_nb.app import HearthSettings
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_gate_for

FLAG = "HEARTH_NB_CREATE_PRESENTATION_ENABLED"
OUTLINE = """Create a presentation: Field Trip
Slide: Setup
- Reserve the room
- Print the map
Slide: Supplies
- Pack notebooks"""


@pytest.fixture
def telegram_presentation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_PROGRESS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "0")
    settings = HearthSettings(
        data_dir=tmp_path / "data", ollama_base_url="http://127.0.0.1:1",
        ollama_model="synthetic", ollama_num_ctx=4096, ollama_api_key="",
        ollama_keep_alive="0", ollama_preload_on_startup=False, ollama_reasoning_effort=None,
    )
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(
            token="123456789:fake-token", inline_keyboards=False, rich_messages=False,
        ),
        telegram.MessageBus(), settings,
    )
    message_ids = count(1)
    sent = []
    offline = False

    async def send_message(*, text, **kwargs):
        if offline:
            raise PermissionError("Synthetic Telegram delivery failure")
        sent.append(text)
        return SimpleNamespace(message_id=next(message_ids))

    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    channel._app_ready.set()

    def turn(text, *, chat="829", sender="829", fail_delivery=False):
        nonlocal offline
        offline = fail_delivery
        sent.clear()
        message = telegram.InboundMessage(
            channel="telegram", chat_id=chat, sender_id=sender, content=text,
            metadata={"message_id": next(message_ids)},
        )
        asyncio.run(telegram.deliver_turn(channel, settings, "", message))
        return "\n".join(sent)

    return settings, turn, settings.data_dir / "files" / "829" / "Field-Trip.pptx"


def test_delivered_presentation_only_saves_for_requester_in_original_chat(telegram_presentation):
    settings, turn, destination = telegram_presentation
    assert not turn(OUTLINE, fail_delivery=True)
    pending = approval_gate_for(settings).get_pending("829")
    assert pending is not None, "Telegram text did not queue the presentation approval"
    yes = f"yes:{pending.action_id}"
    assert not destination.parent.parent.exists()

    # A failed send left the request pending. The first Yes only resends the preview.
    preview = turn(yes)
    assert str(destination.resolve()) in preview
    assert "approval" in preview.lower()
    assert not destination.parent.parent.exists()

    assert "approval" in turn(yes, sender="830").lower()
    assert "approval" in turn(yes, chat="830").lower()
    assert not destination.parent.parent.exists()

    assert f"Saved the presentation to {destination.resolve()}" in turn(yes)
    deck = Presentation(destination)
    assert [slide.shapes.title.text for slide in deck.slides] == ["Field Trip", "Setup", "Supplies"]
    assert [
        [paragraph.text for paragraph in slide.placeholders[1].text_frame.paragraphs]
        for slide in list(deck.slides)[1:]
    ] == [["Reserve the room", "Print the map"], ["Pack notebooks"]]

    destination.unlink()
    assert "approval" in turn(yes).lower()
    assert list(destination.parent.iterdir()) == []


@pytest.mark.parametrize("finish", ["decline", "disable", "existing"])
def test_presentation_approval_preserves_files_on_refusal(telegram_presentation, monkeypatch, finish):
    settings, turn, destination = telegram_presentation
    assert str(destination.resolve()) in turn(OUTLINE)
    pending = approval_gate_for(settings).get_pending("829")
    assert pending is not None
    yes = f"yes:{pending.action_id}"
    if finish == "decline":
        assert "cancel" in turn(f"no:{pending.action_id}").lower()
    elif finish == "disable":
        monkeypatch.delenv(FLAG)
        assert "disabled" in turn(yes).lower()
    else:
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"Existing synthetic file")
        assert "already exists" in turn(yes)
        assert destination.read_bytes() == b"Existing synthetic file"
        assert list(destination.parent.iterdir()) == [destination]
        return
    assert not destination.parent.parent.exists()
